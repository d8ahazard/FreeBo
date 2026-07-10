#!/usr/bin/env python3
"""Build clean XTTS voice-clone references from any audio/video source.

The clone quality is only as good as the reference: music, SFX, crosstalk, or other speakers in the ref
make XTTS clone a mush instead of the voice. This tool makes the workflow repeatable:

  1) Find clean single-speaker windows (prints Whisper segments with timestamps):
       python scripts/make_clone_ref.py transcribe <youtube-id-or-url-or-file>

  2) Cut those windows into a cleaned reference (denoised, loudness-normalized, 24 kHz mono):
       python scripts/make_clone_ref.py cut arnold <source> 12.5-24 51-63.5
     Each extra `cut` run with --extra appends refN.wav instead of overwriting ref.wav —
     the eyes service passes ALL ref*.wav files to XTTS (multi-reference = better similarity).

  3) Hear the result (needs the eyes service running):
       python scripts/make_clone_ref.py test arnold "Come with me if you want to live."

Refs land in data/voices/clones/<name>/ref*.wav; downloads are cached in data/voices/raw_clips/.
Aim for 2-3 windows of ~8-15 s each of CONTINUOUS solo speech (no music beds, no second voice).
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
VOICES_DIR = Path(os.environ.get("AUTOBOT_VOICES_DIR", str(REPO / "data" / "voices")))
CLONES_DIR = Path(os.environ.get("AUTOBOT_CLONES_DIR", str(VOICES_DIR / "clones")))
RAW_DIR = VOICES_DIR / "raw_clips"

# Cleanup chain: kill rumble, denoise steady background (score/hiss survive partially, but it helps),
# then normalize loudness so multi-ref clips match level. 24 kHz mono = XTTS's native rate.
CLEAN_FILTER = "highpass=f=80,afftdn=nf=-28,loudnorm=I=-18:TP=-2:LRA=8,aresample=24000"


def _die(msg: str) -> "sys.NoReturn":
    print(msg, file=sys.stderr)
    raise SystemExit(2)


def _fetch(source: str) -> Path:
    """Resolve a source to a local audio file: pass local paths through, yt-dlp anything else."""
    p = Path(source)
    if p.is_file():
        return p
    if not shutil.which("yt-dlp"):
        _die("yt-dlp not found (pip install yt-dlp) and source is not a local file")
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    vid = re.sub(r"[^A-Za-z0-9_-]", "_", source.rsplit("=", 1)[-1].rsplit("/", 1)[-1])[:40]
    out = RAW_DIR / f"src_{vid}.wav"
    if out.is_file():
        print(f"[fetch] cached: {out}")
        return out
    print(f"[fetch] downloading {source} ...")
    subprocess.run(["yt-dlp", "-x", "--audio-format", "wav", "--remote-components", "ejs:github",
                    "-o", str(out.with_suffix(".%(ext)s")), source], check=True)
    if not out.is_file():
        _die(f"download produced no {out}")
    return out


def cmd_transcribe(args) -> int:
    src = _fetch(args.source)
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        _die("faster-whisper not installed in this Python (pip install faster-whisper)")
    model_name = "base.en" if args.language == "en" else "base"
    print(f"[transcribe] {src} ({model_name}, {args.language}, CPU int8) ...")
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    segments, _info = model.transcribe(str(src), language=args.language, vad_filter=True)
    for seg in segments:
        print(f"{seg.start:7.1f} - {seg.end:7.1f}  {seg.text.strip()}", flush=True)
    print("\nPick windows of CONTINUOUS solo speech (no music/second voice), then:\n"
          f"  python scripts/make_clone_ref.py cut <name> {args.source} <start-end> [<start-end> ...]")
    return 0


def _parse_window(w: str) -> tuple[float, float]:
    try:
        a, b = w.split("-")
        start, end = float(a), float(b)
    except ValueError:
        _die(f"bad window {w!r} (expected start-end in seconds, e.g. 12.5-24)")
    if end <= start:
        _die(f"bad window {w!r}: end must be after start")
    return start, end


def _next_ref_path(d: Path) -> Path:
    n = 2
    while (d / f"ref{n}.wav").exists():
        n += 1
    return d / f"ref{n}.wav"


def cmd_cut(args) -> int:
    if not shutil.which("ffmpeg"):
        _die("ffmpeg not found on PATH")
    safe = "".join(c for c in args.name.strip().lower().replace(" ", "_") if c.isalnum() or c in "_-")
    if not safe:
        _die(f"bad clone name {args.name!r}")
    src = _fetch(args.source)
    windows = [_parse_window(w) for w in args.windows]
    total = sum(e - s for s, e in windows)
    if not 5.0 <= total <= 60.0:
        print(f"[warn] total reference length {total:.1f}s — XTTS works best with ~15-40s", file=sys.stderr)

    d = CLONES_DIR / safe
    d.mkdir(parents=True, exist_ok=True)
    dest = _next_ref_path(d) if args.extra else (d / "ref.wav")
    if not args.extra:
        # Fresh primary ref: drop stale extra refs so old noisy material can't pollute the multi-ref set.
        for old in d.glob("ref*.wav"):
            old.unlink()

    trims = ";".join(f"[0:a]atrim={s}:{e},asetpts=PTS-STARTPTS[w{i}]" for i, (s, e) in enumerate(windows))
    inputs = "".join(f"[w{i}]" for i in range(len(windows)))
    graph = f"{trims};{inputs}concat=n={len(windows)}:v=0:a=1,{CLEAN_FILTER}[out]"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                    "-filter_complex", graph, "-map", "[out]", "-ac", "1", str(dest)], check=True)
    if not dest.is_file() or dest.stat().st_size == 0:
        _die("ffmpeg produced no audio")
    print(f"[cut] wrote {dest} ({total:.1f}s from {len(windows)} window(s), cleaned)")
    print(f"[cut] refs for '{safe}': {[p.name for p in sorted(d.glob('ref*.wav'))]}")
    print(f"Listen-test:  python scripts/make_clone_ref.py test {safe} \"Hello there.\"")
    return 0


def cmd_test(args) -> int:
    import json
    import urllib.request
    url = os.environ.get("VLM_URL", "http://127.0.0.1:8360") + "/tts/clone"
    body = json.dumps({"text": args.text, "voice": args.name}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    print(f"[test] {url} voice={args.name} ...")
    with urllib.request.urlopen(req, timeout=300) as r:  # noqa: S310 - localhost eyes service
        wav = r.read()
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    out = RAW_DIR / f"test_{args.name}.wav"
    out.write_bytes(wav)
    print(f"[test] wrote {out} ({len(wav)} bytes) — listen and judge")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Build clean XTTS clone references")
    sub = ap.add_subparsers(dest="cmd", required=True)

    t = sub.add_parser("transcribe", help="print Whisper segments with timestamps for window picking")
    t.add_argument("source", help="YouTube id/URL or local audio/video file")
    t.add_argument("--language", default="en", help="speech language code (multilingual Whisper when not en)")
    t.set_defaults(fn=cmd_transcribe)

    c = sub.add_parser("cut", help="cut windows into a cleaned ref.wav (or refN.wav with --extra)")
    c.add_argument("name", help="clone name (data/voices/clones/<name>/)")
    c.add_argument("source", help="YouTube id/URL or local audio/video file")
    c.add_argument("windows", nargs="+", help="one or more start-end windows in seconds, e.g. 12.5-24")
    c.add_argument("--extra", action="store_true", help="append as refN.wav instead of replacing ref.wav")
    c.set_defaults(fn=cmd_cut)

    s = sub.add_parser("test", help="synthesize a line via the eyes service /tts/clone and save it")
    s.add_argument("name", help="clone name")
    s.add_argument("text", help="text to speak")
    s.set_defaults(fn=cmd_test)

    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
