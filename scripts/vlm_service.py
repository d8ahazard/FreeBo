"""FreeBo vision service — Qwen3-VL describes the scene; Depth Anything measures the clearance.

This is the VISION half of FreeBo's modular brain (hearing = faster-whisper, speech = Piper, both in the
main app). Two models with strictly separated jobs:

  * SEMANTICS (Qwen3-VL): SCENE/OBJECTS/PEOPLE/FOCUS — what things are. Chosen after MiniCPM-V proved
    spatially blind in practice AND on benchmarks (GroundingME spatial: MiniCPM-V-4.5 scores 4/100 — rank
    24/28; the Qwen3-VL family is the top open-weight line for spatial grounding/embodied use).
  * GEOMETRY (Depth Anything V2, metric-indoor): PATHS/NEAREST — whether the robot can DRIVE somewhere.
    A language model guessing "blocked/open" from RGB was the root cause of phantom obstacles; monocular
    metric depth answers that question deterministically in ~30 ms (this is the standard monocular-robot
    approach, e.g. the Nav2 depth-AI costmap pipeline). The VLM is no longer trusted for clearance: its
    PATHS/NEAREST lines are REPLACED by depth-derived ones whenever the depth model is available.

Endpoints (Starlette):
  GET  /health
  POST /vlm/decide    {frames_b64:[...], mode, heard, describe, persona, robot_name, directive}
                      -> {ok, text, action, eyes, person, note}   (VLM-as-whole-brain: see + decide)
  POST /vlm/perceive  {frames_b64:[...], robot_name, persona, focus}
                      -> {ok, text, clearance}  (hybrid: SCENE/OBJECTS/PEOPLE + depth PATHS/NEAREST)
  POST /vlm/clearance {frames_b64:[...]}
                      -> {ok, left, center, right, nearest_m, close_ahead, stats, ms}   (depth only, fast)
  POST /vlm/observe   {frames_b64:[...], heard, robot_name, persona}
                      -> {ok, thoughts}   (free-form think-out-loud, for testing)
  POST /tts/clone     {text, voice} -> audio/wav (24 kHz mono)   (XTTS-v2 voice clone; 503 if unavailable)
  GET  /tts/voices    -> {ok, voices:[...]}   (clone names with a reference clip on disk)
"""
from __future__ import annotations

import base64
import io
import os
import re
import threading
import time

os.environ.setdefault("HF_HOME", r"D:\models\hf-cache")
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")   # the Xet backend was failing downloads (IncompleteBody)
# Persist the flash-linear-attention Triton kernels across restarts. The first-ever compile is slow
# (~90s); with a warm cache a restart is ~15s, and the startup warmup below pays it before serving.
os.environ.setdefault("TRITON_CACHE_DIR", r"D:\models\triton-cache")
# This model's decode is per-step overhead bound (it's only ~1.3B params); fla's CUDA-graph path cuts the
# per-token kernel-launch overhead noticeably (~150 -> ~120 ms/tok here). Must be set before fla imports.
os.environ.setdefault("FLA_USE_CUDA_GRAPH", "1")
# Torch backend only — a broken TensorFlow/Flax in this env otherwise crashes the transformers import.
os.environ["USE_TF"] = "0"
os.environ["USE_FLAX"] = "0"
os.environ["TRANSFORMERS_NO_ADVISORY_WARNINGS"] = "1"

MODEL = os.environ.get("VLM_MODEL", "Qwen/Qwen3-VL-8B-Instruct")
_IS_MINICPM = "minicpm" in MODEL.lower()   # MiniCPM needs its own downsample/slicing kwargs; Qwen does not
DS = os.environ.get("VLM_DOWNSAMPLE", "16x")   # MiniCPM-V visual-token downsample; must match in generate()
HOST = os.environ.get("VLM_HOST", "127.0.0.1")
PORT = int(os.environ.get("VLM_PORT", "8360"))
MAX_W = int(os.environ.get("VLM_MAX_W", "640"))   # downscale frames for speed (Qwen handles small images well)
MAX_SLICES = int(os.environ.get("VLM_MAX_SLICES", "2"))  # MiniCPM image slicing: fewer slices => far fewer
#   visual tokens => faster prefill. 2 keeps a global view + light detail, plenty for obstacle/nav decisions.

# --- metric depth for drivability (the navigation-grade PATHS/NEAREST source) ---
DEPTH_MODEL = os.environ.get("VLM_DEPTH_MODEL", "depth-anything/Depth-Anything-V2-Metric-Indoor-Small-hf")
# Thresholds in (approximate) meters. Monocular metric depth on this fisheye-ish camera is only roughly
# scaled, so these are deliberately env-tunable; calibrated live against wall / open-floor test frames.
DEPTH_OPEN_M = float(os.environ.get("VLM_DEPTH_OPEN_M", "1.4"))    # sector median >= this -> open
DEPTH_BLOCK_M = float(os.environ.get("VLM_DEPTH_BLOCK_M", "0.55"))  # sector median < this -> blocked
DEPTH_CLOSE_M = float(os.environ.get("VLM_DEPTH_CLOSE_M", "0.45"))  # center p10 < this -> close_ahead
# Analysis band: rows of the frame that contain the drivable corridor for a 20cm-tall robot. The very top is
# ceiling/far wall (irrelevant), the very bottom is the immediate floor at the robot's feet + the OSD strip.
DEPTH_BAND_TOP = float(os.environ.get("VLM_DEPTH_BAND_TOP", "0.35"))
DEPTH_BAND_BOT = float(os.environ.get("VLM_DEPTH_BAND_BOT", "0.92"))

# --- XTTS-v2 voice cloning (optional; `pip install coqui-tts` in this venv) ---
# Reference clips live in data/voices/clones/<name>/ref.wav (uploaded via the main app's
# POST /api/voice/clone). Same repo checkout as the main app, so the directory is shared.
from pathlib import Path  # noqa: E402

_REPO = Path(__file__).resolve().parents[1]
CLONES_DIR = Path(os.environ.get("VLM_CLONES_DIR", str(_REPO / "data" / "voices" / "clones")))
XTTS_MODEL = os.environ.get("VLM_XTTS_MODEL", "tts_models/multilingual/multi-dataset/xtts_v2")

_model = None
_proc = None
_depth = None   # (image_processor, depth_model) once loaded
_xtts = None    # Coqui TTS instance once loaded; () = tried and unavailable
_load_lock = threading.Lock()
_xtts_gen_lock = threading.Lock()   # one synthesis at a time — shares the GPU with the VLM
_last_turn = {"dir": "right"}
ACTIONS = {"forward", "back", "backward", "left", "right", "stop", "none"}
# Movement guidance (mirror of autobot/brain/motion_model.guidance_text — kept inline because this service
# runs in its own venv). The robot's drivetrain is twitchy with deadbands and no distance sensor, so bias the
# coarse decision toward turning-to-inspect over charging forward; the cerebellum owns the actual speeds.
NAV_GUIDANCE = (
    "You roll on treads and can PIVOT IN PLACE. A low-level controller handles speed and confirms each move, "
    "and it takes only SHORT steps — so you don't need a perfectly empty scene to move. Your DEFAULT is to "
    "EXPLORE: when there's open floor ahead (even a meter or two, partial clutter to the sides is fine), go "
    "'forward' to cover ground. Only 'left'/'right' to turn when something is CLOSE directly ahead or you've "
    "reached a wall/dead end. Don't just spin in place — keep moving into new space.")
EYES = {"neutral", "happy", "sad", "angry", "surprised", "sleepy", "love", "dizzy",
        "blink", "curious", "excited", "scared", "confused", "wink", "cool"}


def _warmup() -> None:
    """First generation pays one-time costs (MiniCPM: Triton JIT for its linear-attention kernels; Qwen:
    CUDA graph/kernels autotune). Do it at load time, before we serve, so the brain's first real request
    hits warm kernels instead of a multi-second compile."""
    try:
        from PIL import Image
        t = time.time()
        _gen(Image.new("RGB", (MAX_W, int(MAX_W * 0.6)), (0, 0, 0)), "Reply only: ACTION: stop", 16)
        print(f"[vlm] warmup done in {time.time() - t:.1f}s", flush=True)
    except Exception as e:  # noqa: BLE001 — warmup is best-effort; never block serving on it
        print(f"[vlm] warmup skipped ({type(e).__name__}: {e})", flush=True)


def load_model():
    global _model, _proc
    if _model is not None:
        return
    with _load_lock:                       # serialize: concurrent requests must not all enter from_pretrained
        if _model is not None:
            return
        import torch
        from transformers import AutoModelForImageTextToText, AutoProcessor
        print(f"[vlm] loading {MODEL} (first run downloads the weights) ...", flush=True)
        proc = AutoProcessor.from_pretrained(MODEL, trust_remote_code=True)
        # flash_attention_2 speeds up the model's `full_attention` layers; fall back to sdpa if the build
        # doesn't support it so a missing kernel never turns into a hard failure.
        common = dict(dtype=torch.bfloat16, device_map="cuda", trust_remote_code=True)
        try:
            mdl = AutoModelForImageTextToText.from_pretrained(
                MODEL, attn_implementation="flash_attention_2", **common).eval()
            attn = "flash_attention_2"
        except Exception as e:  # noqa: BLE001
            print(f"[vlm] flash_attention_2 unavailable ({type(e).__name__}); using sdpa", flush=True)
            mdl = AutoModelForImageTextToText.from_pretrained(
                MODEL, attn_implementation="sdpa", **common).eval()
            attn = "sdpa"
        _proc, _model = proc, mdl
        print(f"[vlm] ready — VRAM {torch.cuda.memory_allocated()/1e9:.1f} GB, attn={attn}", flush=True)
        _warmup()


def load_depth():
    """Load the metric depth model (tiny: ~25M params). Fail-soft: on any error the service keeps serving
    and clearance simply reports unavailable — the brain then falls back to VLM-text clearance."""
    global _depth
    if _depth is not None:
        return _depth
    with _load_lock:
        if _depth is not None:
            return _depth
        try:
            from transformers import AutoImageProcessor, AutoModelForDepthEstimation
            print(f"[vlm] loading depth model {DEPTH_MODEL} ...", flush=True)
            p = AutoImageProcessor.from_pretrained(DEPTH_MODEL)
            m = AutoModelForDepthEstimation.from_pretrained(DEPTH_MODEL).to("cuda").eval()
            _depth = (p, m)
            print("[vlm] depth ready", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[vlm] depth model unavailable ({type(e).__name__}: {e})", flush=True)
            _depth = ()
    return _depth


def _depth_map(img):
    """Metric depth (meters, HxW numpy) for a PIL image. fp32 — the model is tiny, no need for tricks."""
    import torch
    p, m = _depth
    inputs = p(images=img, return_tensors="pt").to("cuda")
    with torch.no_grad():
        out = m(**inputs)
    d = torch.nn.functional.interpolate(out.predicted_depth.unsqueeze(1), size=(img.height, img.width),
                                        mode="bicubic", align_corners=False)[0, 0]
    return d.cpu().numpy()


def _classify_m(p50: float) -> str:
    if p50 < DEPTH_BLOCK_M:
        return "blocked"
    if p50 >= DEPTH_OPEN_M:
        return "open"
    return "partial"


def clearance(frames_b64) -> dict:
    """Deterministic drivability from monocular metric depth: split the drive-corridor band of the frame
    into left/center/right sectors and classify each by its median depth. NOT a language model's opinion —
    the same frame always yields the same answer, in ~30 ms."""
    if not load_depth():
        return {"ok": False, "error": "depth model unavailable"}
    if not frames_b64:
        return {"ok": False, "error": "no frame"}
    import numpy as np
    t0 = time.time()
    img = _img(frames_b64[-1])
    d = _depth_map(img)
    h, w = d.shape
    band = d[int(h * DEPTH_BAND_TOP):int(h * DEPTH_BAND_BOT), :]
    out: dict = {"ok": True}
    stats: dict = {}
    for name, sec in (("left", band[:, : w // 3]), ("center", band[:, w // 3: 2 * w // 3]),
                      ("right", band[:, 2 * w // 3:])):
        p10, p50, p90 = (float(np.percentile(sec, q)) for q in (10, 50, 90))
        out[name] = _classify_m(p50)
        stats[name] = {"p10": round(p10, 2), "p50": round(p50, 2), "p90": round(p90, 2)}
    nearest = stats["center"]["p10"]
    out.update(nearest_m=nearest, close_ahead=nearest < DEPTH_CLOSE_M, stats=stats,
               ms=round((time.time() - t0) * 1000.0, 1))
    return out


def _clearance_lines(c: dict) -> tuple[str, str]:
    """Render a depth clearance as the same PATHS/NEAREST lines the brain's parser already understands, so
    depth truth drops into the existing caption pipeline unchanged."""
    paths = f"PATHS: left={c['left']} center={c['center']} right={c['right']}"
    n = float(c["nearest_m"])
    if c["center"] == "open" and n >= 1.5:
        nearest = f"NEAREST: none (clear for ~{n:.1f}m ahead)"
    elif n < 0.15:
        nearest = "NEAREST: obstacle touching, directly ahead"
    elif n < 0.5:
        nearest = f"NEAREST: obstacle very close (~{n:.1f}m) ahead"
    elif n < 1.5:
        nearest = f"NEAREST: obstacle near (~{n:.1f}m) ahead"
    else:
        nearest = f"NEAREST: nothing within ~{n:.1f}m ahead"
    return paths, nearest


def _merge_depth_lines(text: str, c: dict) -> str:
    """Replace the VLM's guessed PATHS/NEAREST lines with depth-measured ones (the VLM is not trusted for
    geometry). FOCUS stays last so cortex-requested detail remains at the end of the caption."""
    lines = [ln for ln in text.splitlines()
             if not ln.strip().upper().startswith(("PATHS:", "NEAREST:"))]
    paths, nearest = _clearance_lines(c)
    focus = [ln for ln in lines if ln.strip().upper().startswith("FOCUS:")]
    rest = [ln for ln in lines if not ln.strip().upper().startswith("FOCUS:")]
    return "\n".join(rest + [paths, nearest] + focus)


def load_xtts():
    """Lazy-load XTTS-v2. Fail-soft: if coqui-tts isn't installed (or the model can't load), the endpoint
    503s and the main app's tts falls back to Piper — cloning is an upgrade, never a point of failure."""
    global _xtts
    if _xtts is not None:
        return _xtts
    with _load_lock:
        if _xtts is not None:
            return _xtts
        try:
            os.environ.setdefault("COQUI_TOS_AGREED", "1")
            from TTS.api import TTS as CoquiTTS
            print(f"[xtts] loading {XTTS_MODEL} (first run downloads ~2 GB) ...", flush=True)
            t = time.time()
            _xtts = CoquiTTS(XTTS_MODEL).to("cuda")
            print(f"[xtts] ready in {time.time() - t:.1f}s", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[xtts] unavailable ({type(e).__name__}: {e}) — pip install coqui-tts", flush=True)
            _xtts = ()
    return _xtts


def clone_voice_names() -> list[str]:
    """Clone names = subdirectories of CLONES_DIR that contain a reference clip."""
    try:
        return sorted(d.name for d in CLONES_DIR.iterdir()
                      if d.is_dir() and any(d.glob("ref.*")))
    except OSError:
        return []


def _clone_refs(voice: str) -> list[str]:
    """ALL reference clips for a clone (ref.wav, ref2.wav, ...). XTTS accepts a list of speaker wavs and
    multi-reference conditioning tracks the voice noticeably better than a single clip."""
    d = CLONES_DIR / voice
    if not d.is_dir():
        return []
    return [str(p) for p in sorted(d.glob("ref*.*"))]


def tts_clone(text: str, voice: str) -> bytes | None:
    """Synthesize `text` in the cloned voice -> WAV bytes (24 kHz mono, XTTS native rate). The caller
    (autobot/brain/tts.py) runs its own ffmpeg conversion + FX, so no resampling here."""
    if not load_xtts():
        return None
    refs = _clone_refs(voice)
    if not refs or not (text or "").strip():
        return None
    import io as _io
    import wave

    import numpy as np
    with _xtts_gen_lock:
        pcm = _xtts.tts(text=text.strip(), speaker_wav=refs, language="en")
    a = np.asarray(pcm, dtype=np.float32)
    a = np.clip(a, -1.0, 1.0)
    buf = _io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes((a * 32767.0).astype(np.int16).tobytes())
    return buf.getvalue()


def _img(b64: str):
    from PIL import Image
    im = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
    if im.width > MAX_W:
        im = im.resize((MAX_W, int(im.height * MAX_W / im.width)))
    return im


def _gen(img, prompt: str, max_new_tokens: int = 160) -> str:
    import torch
    messages = [{"role": "user", "content": [
        {"type": "image", "image": img}, {"type": "text", "text": prompt}]}]
    # MiniCPM-only: downsample_mode / max_slice_nums are image-processor kwargs passed via processor_kwargs
    # (transformers 5.x deprecates loose **kwargs). downsample_mode is repeated to generate() because the
    # model must merge visual tokens the same way the processor sliced them. Qwen3-VL needs neither.
    tmpl_kw = {"processor_kwargs": {"downsample_mode": DS, "max_slice_nums": MAX_SLICES}} if _IS_MINICPM else {}
    gen_kw = {"downsample_mode": DS} if _IS_MINICPM else {}
    inputs = _proc.apply_chat_template(
        messages, tokenize=True, add_generation_prompt=True, return_dict=True, return_tensors="pt",
        **tmpl_kw).to(_model.device)
    with torch.no_grad():
        out = _model.generate(**inputs, **gen_kw, max_new_tokens=max_new_tokens, do_sample=False)
    trimmed = [o[len(i):] for i, o in zip(inputs.input_ids, out)]
    return _proc.batch_decode(trimmed, skip_special_tokens=True,
                              clean_up_tokenization_spaces=False)[0].strip()


def _mode_directive(mode: str, directive: str, robot_name: str, persona: str) -> str:
    if mode == "conversational":
        return ("You are talking with someone. Stay put; only turn left/right to keep them centered. "
                "Do NOT drive forward/back.")
    if mode == "command" and directive:
        return (f"Your current goal: {directive}. Pursue it — scan by turning to find the target, then drive "
                f"toward it. ")
    return ("Explore: actively head into open space and through doorways and COVER GROUND — drive forward "
            "whenever there's open floor ahead (take a short step, then re-check). Only turn when something is "
            "close directly ahead or you hit a wall/dead end. Keep moving to new areas; don't linger or spin.")


def _parse(raw: str):
    see = think = ""
    action, eyes = "", ""
    for line in raw.splitlines():
        m = re.match(r"\s*(SEE|THINK|ACTION|EYES)\s*[:\-]\s*(.+)", line, re.I)
        if not m:
            continue
        key, val = m.group(1).upper(), m.group(2).strip()
        if key == "SEE":
            see = val
        elif key == "THINK":
            think = val
        elif key == "ACTION":
            action = (re.split(r"[^a-zA-Z]", val.lower().strip()) or [""])[0]
        elif key == "EYES":
            eyes = (re.split(r"[^a-zA-Z]", val.lower().strip()) or [""])[0]
    return see, think, action, eyes


def _turn():
    d = _last_turn["dir"]
    _last_turn["dir"] = "left" if d == "right" else "right"
    return d


def decide(frames_b64, mode: str = "explore", heard: str = "", language: str = "en",
           describe: bool = False, persona: str = "", robot_name: str = "FreeBo", directive: str = "",
           style: str = "", heard_contextual: bool = False) -> dict:
    load_model()
    if not frames_b64:
        return {"ok": True, "text": "", "action": "none", "eyes": "curious", "blind": True}
    img = _img(frames_b64[-1])
    # 600, not 200: the persona-pack identities are 300-400 chars and were getting chopped mid-sentence.
    persona = (persona or "a curious, friendly companion robot")[:600]
    style = (style or "").strip()[:500]   # the personality preset's STYLE block (HOW the robot talks)
    style_txt = f"\n{style}" if style else ""
    robot_name = robot_name or "FreeBo"

    # Heard speech: reply in-character (a real conversational answer that reasons about the scene if relevant).
    if heard:
        relevance = ("This may be ambient speech. If it is not plausibly a continuation of your current "
                     "conversation or directed at you, reply with exactly IGNORE. " if heard_contextual else "")
        reply = _gen(img, f"You are {robot_name}, {persona}.{style_txt}\nYou can see the scene above. "
                          f"Someone said: \"{heard}\". {relevance}Reply in ONE short, natural, in-character "
                          f"spoken sentence.", 80)
        return {"ok": True, "text": reply.strip().strip('"'), "action": "none", "eyes": "happy", "spoke": True}

    directive_txt = _mode_directive(mode, directive, robot_name, persona)

    # Decode is the cost (~110 ms/token), so token COUNT is the latency knob. The common roaming cycles
    # (describe off, not a goal-pursuit command) don't use the SEE/THINK text — the brain throws it away and
    # only acts on ACTION/EYES — so generate just those two lines (~10 tokens => ~1.5s instead of ~5s). The
    # full reasoned SEE/THINK output is kept for describe / command / heard cycles where the brain speaks it.
    if not describe and mode != "command":
        prompt = (
            f"You are {robot_name}, a small two-wheeled robot looking through your camera at the image above.\n"
            f"{directive_txt}\n{NAV_GUIDANCE}\n\n"
            "Decide your single next move. Reply in EXACTLY two lines, nothing else:\n"
            "ACTION: <forward|left|right|back|stop>\n"
            "EYES: <neutral|happy|curious|surprised|excited|confused|sad>")
        raw = _gen(img, prompt, 24)
        _see, _think, action, eyes = _parse(raw)
        if action not in ACTIONS:
            action = "forward" if "forward" in raw.lower() else _turn()
        if action == "none":
            action = "stop"
        if eyes not in EYES:
            eyes = "curious"
        if mode == "conversational" and action in ("forward", "back", "backward"):
            action = "none"
        return {"ok": True, "text": "", "action": action, "eyes": eyes, "person": False,
                "note": "", "raw": raw[:200], "fast": True}

    prompt = (
        f"You are {robot_name}, {persona}.{style_txt}\nYou are a small two-wheeled robot looking through "
        f"your camera at the image above.\n{directive_txt}\n{NAV_GUIDANCE}\n\n"
        "Reason about the scene, then decide your single next move. Reply in EXACTLY this format, one item per "
        "line, nothing else:\n"
        "SEE: <one concrete sentence describing what is actually in front of you>\n"
        "THINK: <one short sentence: the smart move and why (mention obstacles/open space)>\n"
        "ACTION: <forward|left|right|back|stop>\n"
        "EYES: <neutral|happy|curious|surprised|excited|confused|sad>")
    raw = _gen(img, prompt, 160)
    see, think, action, eyes = _parse(raw)

    if action not in ACTIONS:
        action = "forward" if "forward" in raw.lower() else _turn()
    if action == "none":
        action = "stop"
    if eyes not in EYES:
        eyes = "curious"
    # conversational guard (also enforced by the safety floor): never translate
    if mode == "conversational" and action in ("forward", "back", "backward"):
        action = "none"

    person = bool(re.search(r"\b(person|people|man|woman|someone|child|kid|human)\b", see, re.I))
    # The robot only SPEAKS aloud when addressed (the `heard` branch above returns spoken `text`). On
    # autonomous cycles we DON'T narrate — the SEE/THINK reasoning still goes to the UI thought feed via
    # `note`, but `text` stays empty so the robot isn't talking every time it moves.
    note = ("SEE: " + see.strip() + (" — THINK: " + think.strip() if think.strip() else "")).strip(" -")
    return {"ok": True, "text": "", "action": action, "eyes": eyes,
            "person": person, "note": note, "raw": raw[:400]}


PERCEIVE_PROMPT = (
    "You are the navigation eyes of {name}, a small two-wheeled robot 20cm tall, camera near the floor. "
    "Look at this camera frame.\n"
    "If the image is grey static, blank, garbled, or noise (a BROKEN video frame, not a real scene), reply "
    "with EXACTLY one word: BADFRAME — and nothing else. A dark room or a close-up of a wall/floor IS a real "
    "scene: describe it normally (e.g. PATHS: center=blocked), never as BADFRAME.\n"
    "Otherwise reply in EXACTLY these five labeled lines, nothing else:\n"
    "SCENE: <one sentence: the kind of room/space and overall layout>\n"
    "OBJECTS: <notable things you see, comma-separated; or 'nothing notable'>\n"
    "PEOPLE: <people or pets and what they're doing; or 'none'>\n"
    "PATHS: left=<open|partial|blocked> center=<open|partial|blocked> right=<open|partial|blocked>\n"
    "NEAREST: <the single closest obstacle in the robot's way and its rough distance: touching | very close "
    "(under 0.5m) | near (0.5-1.5m) | far (over 1.5m); or 'none'>\n"
    "The PATHS line MUST use exactly that key=value format — for example: "
    "'PATHS: left=open center=partial right=blocked'. "
    "'open' means several meters of clear drivable floor that direction, 'partial' means some floor but "
    "furniture/clutter within about a meter, 'blocked' means a wall or obstacle immediately there. "
    "Judge from the FLOOR the robot can drive on, not table/counter surfaces.")


_PERCEIVE_LABELS = ("SCENE:", "OBJECTS:", "PEOPLE:", "PATHS:", "NEAREST:", "FOCUS:")


def _clean_perceive(text: str) -> str:
    """Keep only the labeled answer lines. The model sometimes echoes prompt instructions or the camera's
    OSD watermark after its answer — junk that pollutes the cortex's 'what I see' and the parser."""
    t = (text or "").strip()
    if "BADFRAME" in t.upper() and len(t) < 40:
        return "BADFRAME"
    kept = [ln.strip() for ln in t.splitlines() if ln.strip().upper().startswith(_PERCEIVE_LABELS)]
    return "\n".join(kept) if kept else t


def perceive(frames_b64, robot_name: str = "FreeBo", persona: str = "", focus: str = "") -> dict:
    """Hybrid-brain perception: a concise, navigation+companion oriented scene description for the tool-calling
    cortex to read as its eyes. No move decision here — just see + describe. `focus` is an optional extra
    instruction from the cortex (e.g. 'look for the cat') appended as a FOCUS line request.

    Geometry override: when the depth model is up, the VLM's PATHS/NEAREST lines are REPLACED with
    depth-measured ones (the VLM guesses geometry; depth measures it), and the structured clearance rides
    along in the response for callers that want numbers instead of text."""
    load_model()
    if not frames_b64:
        return {"ok": True, "text": "", "blind": True}
    img = _img(frames_b64[-1])
    name = robot_name or "FreeBo"
    prompt = PERCEIVE_PROMPT.format(name=name)
    if focus:
        prompt += ("\nAdditionally, after the other lines add:\n"
                   f"FOCUS: <specifically: {focus[:200]} — report what you see about that, or 'not seen'>")
    text = _clean_perceive(_gen(img, prompt, max_new_tokens=160))
    clr = None
    if text != "BADFRAME":   # a garbled frame gives garbage depth too — keep the sentinel authoritative
        try:
            c = clearance(frames_b64)
            if c.get("ok"):
                clr = c
                text = _merge_depth_lines(text, c)
        except Exception as e:  # noqa: BLE001 — depth is an upgrade, never a point of failure
            print(f"[vlm] clearance failed ({type(e).__name__}: {e})", flush=True)
    return {"ok": True, "text": text, "clearance": clr}


def observe(frames_b64, heard: str = "", robot_name: str = "FreeBo", persona: str = "",
            style: str = "") -> dict:
    """Standalone perception+reasoning test: observe the scene (and any heard sound), reason about it, and
    decide what to investigate. Free-form 'think out loud' output for human review."""
    load_model()
    if not frames_b64:
        return {"ok": False, "error": "no frame"}
    img = _img(frames_b64[-1])
    persona = (persona or "a curious, friendly companion robot")[:600]
    style_txt = (style or "").strip()[:500]
    style_txt = f"{style_txt}\n" if style_txt else ""
    sound = (f"You ALSO just heard this through your microphone: \"{heard}\".\n" if heard
             else "You don't hear anything notable right now.\n")
    prompt = (
        f"You are {robot_name}, {persona} — a small wheeled robot seeing through your camera.\n"
        f"{style_txt}{sound}"
        "Think out loud like a curious, intelligent being:\n"
        "1) OBSERVE: describe specifically what you actually see (objects, layout, people), and connect it "
        "to any sound you heard.\n"
        "2) REASON: what's interesting or worth understanding here?\n"
        "3) DECIDE: what would you like to investigate, approach, or do next — and why?\n"
        "Be concrete about THIS scene; don't be generic.")
    text = _gen(img, prompt, max_new_tokens=320)
    return {"ok": True, "thoughts": text, "heard": heard}


def _build_app():
    import asyncio

    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    async def health(request: Request):
        return JSONResponse({"ok": _model is not None, "model": MODEL, "depth_model": DEPTH_MODEL,
                             "depth_ok": bool(_depth), "xtts_ok": bool(_xtts),
                             "clone_voices": clone_voice_names(), "ver": "qwen3-vl+depth"})

    async def tts_clone_ep(request: Request):
        body = await request.json()
        text, voice = str(body.get("text", "")), str(body.get("voice", ""))
        if not text.strip() or not voice.strip():
            return JSONResponse({"ok": False, "error": "text and voice required"}, status_code=400)
        wav = await asyncio.to_thread(tts_clone, text, voice)
        if not wav:
            why = ("no reference clip for voice " + repr(voice) if load_xtts()
                   else "xtts unavailable (pip install coqui-tts in the eyes venv)")
            return JSONResponse({"ok": False, "error": why}, status_code=503)
        return Response(content=wav, media_type="audio/wav")

    async def tts_voices(request: Request):
        return JSONResponse({"ok": True, "voices": clone_voice_names()})

    async def vlm_observe(request: Request):
        body = await request.json()
        res = await asyncio.to_thread(observe, body.get("frames_b64") or [], body.get("heard", ""),
                                      body.get("robot_name", "FreeBo"), body.get("persona", ""),
                                      body.get("style", ""))
        return JSONResponse(res)

    async def vlm_perceive(request: Request):
        body = await request.json()
        res = await asyncio.to_thread(perceive, body.get("frames_b64") or [],
                                      body.get("robot_name", "FreeBo"), body.get("persona", ""),
                                      body.get("focus", ""))
        return JSONResponse(res)

    async def vlm_clearance(request: Request):
        body = await request.json()
        res = await asyncio.to_thread(clearance, body.get("frames_b64") or [])
        return JSONResponse(res)

    async def vlm_decide(request: Request):
        body = await request.json()
        res = await asyncio.to_thread(decide, body.get("frames_b64") or [], body.get("mode", "explore"),
                                      body.get("heard", ""), body.get("language", "en"),
                                      bool(body.get("describe", False)), body.get("persona", ""),
                                      body.get("robot_name", "FreeBo"), body.get("directive", ""),
                                      body.get("style", ""), bool(body.get("heard_contextual", False)))
        return JSONResponse(res)

    return Starlette(routes=[
        Route("/health", health, methods=["GET"]),
        Route("/vlm/decide", vlm_decide, methods=["POST"]),
        Route("/vlm/observe", vlm_observe, methods=["POST"]),
        Route("/vlm/perceive", vlm_perceive, methods=["POST"]),
        Route("/vlm/clearance", vlm_clearance, methods=["POST"]),
        Route("/tts/clone", tts_clone_ep, methods=["POST"]),
        Route("/tts/voices", tts_voices, methods=["GET"]),
    ])


if __name__ == "__main__":
    import uvicorn
    load_model()   # preload before serving so the download/load happens once, not racing on the first requests
    load_depth()   # tiny; loads in seconds and makes the first clearance call fast
    uvicorn.run(_build_app(), host=HOST, port=PORT)
