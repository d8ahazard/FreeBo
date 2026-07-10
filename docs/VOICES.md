# Voices (FreeBo talkback)

FreeBo speaks through the robot's speaker using **local, fast** text-to-speech. Three engines
(`config.tts_engine`, fail-soft fallback chain xtts → piper → os):

- **Piper** (preferred, `AUTOBOT_TTS_ENGINE=piper`): small neural `.onnx` voices, near real-time on CPU,
  fully offline, and swappable — Jarvis-ish, Arnold-ish, or any voice you drop in.
- **XTTS** (`AUTOBOT_TTS_ENGINE=xtts`): TRUE voice clones synthesized by the GPU eyes service
  (`scripts/vlm_service.py` `/tts/clone`, XTTS-v2). Falls back to Piper when the service is down.
- **OS** (`AUTOBOT_TTS_ENGINE=os`): Windows SAPI / macOS `say` / Linux espeak-ng. Zero-setup fallback that
  works even with no voices installed.

> The robot's listen codec is **G.711 µ-law @ 8 kHz mono**, so that's the audio quality ceiling regardless
> of voice — the *voice identity* still comes through, but it's telephone-grade fidelity.

## Persona packs — one click to a full character

The fastest route to "talk like the Terminator": **Config → Personas** in the UI. Each pack bundles a
voice with a matching personality preset and persona text
([autobot/brain/personas.py](../autobot/brain/personas.py)). A pack's voice has two tiers:

1. **Real cloned voice (preferred)** — when an XTTS reference clip exists at
   `data/voices/clones/<pack id>/ref.wav` (the actual actor: Arnold, Paul Bettany's Jarvis, HAL/Douglas
   Rain, Scarlett Johansson's Samantha, Banderas), the pack applies `tts_engine=xtts` +
   `voice=clone:<id>` and the robot speaks in the REAL voice. The catalog reports this as `clone_voice`.
2. **Piper approximation (fallback)** — a curated Piper voice + FX chain (`CHARACTER_PRESETS` in
   [autobot/brain/tts.py](../autobot/brain/tts.py)). Used when no clone ref exists, and automatically
   whenever the eyes service is down (the xtts engine falls back to Piper per-utterance).

Applying a pack downloads the Piper base voice if needed and PATCHes `voice`, `voice_fx`, `personality`,
and `persona` together; everything stays individually adjustable afterward.

| pack | base voice | fx | personality |
|------|-----------|----|-------------|
| Arnold | `en_US-ryan-high` | `terminator` | terminator — blunt, deadpan menace |
| Jarvis | `en_GB-alan-medium` | `jarvis` | butler — dry British politeness |
| HAL | `en_US-lessac-high` | `hal` | hal — serene, quietly ominous |
| Samantha | `en_US-hfc_female-medium` | none | samantha — warm and curious |
| Banderas | `es_ES-davefx-medium` | none | suave — flamboyant Spanish charm |

The pack catalog is served by `/api/state` (`personas`, with per-pack `voice_installed`), so new packs
never need a UI change. Voice-command switching works too: "be the terminator", "be jarvis", "be hal",
"be samantha", "be suave" (owner-gated; acknowledged in the new voice).

## Get voices

From the UI: apply a Persona (auto-downloads), or use **Config → Download a Piper voice by id**. The
backing endpoint is `POST /api/voice/download {"voice": "en_US-amy-medium"}` (fetches the `.onnx` +
config off the event loop). From a terminal:

```sh
python scripts/get_voice.py --list          # see curated aliases
python scripts/get_voice.py arnold           # deep US male for fx=terminator
python scripts/get_voice.py jarvis           # calm British male (Jarvis-ish)
python scripts/get_voice.py --all            # grab the whole curated set
python scripts/get_voice.py en_US-amy-medium # any raw id from rhasspy/piper-voices
```

Voices land in `data/voices/*.onnx` (gitignored). Then pick one in the UI **Config → Voice**, or set
`AUTOBOT_VOICE` (the voice id = the `.onnx` filename without extension). If the configured voice isn't on
disk, resolution falls back (first available voice, then OS TTS) and the UI shows a warning.

Browse the full open collection at <https://huggingface.co/rhasspy/piper-voices>. Any `.onnx` + `.onnx.json`
pair placed in `data/voices/` is auto-detected.

## Voice effects

`voice_fx` (UI **Config → Voice effect**, or `AUTOBOT_VOICE_FX`) applies a post-synthesis ffmpeg filter
chain to WHATEVER engine/voice is selected, so it stacks with any Piper voice or XTTS clone:

| fx | what it does | pair with |
|----|--------------|-----------|
| `terminator` | pitch down ~4 semitones + tight metallic doubling + compression | a deep male voice (`arnold`/`ryan`) |
| `jarvis` | crisp EQ (high-pass + treble) + gentle compression — polished AI-assistant sheen | `en_GB-alan-medium` |
| `hal` | slight pitch-down, deliberately ~5% slow, flattened dynamics + faint reverb | `en_US-lessac-high` |
| `chipmunk` | pitch up + tempo-corrected | any voice |
| `demon` | very deep + roomy echo | any voice |

The chains live in `FX_FILTERS` in [autobot/brain/tts.py](../autobot/brain/tts.py) (tempo is corrected
after the `asetrate` pitch shift, so speech speed stays natural — except `hal`, which stays slow on
purpose). Valid names are `VOICE_FX_NAMES` in `config.py`; the UI dropdown renders from `/api/state`
(`tts.fx`). Personality (how it TALKS — see [AI_BRAIN.md](AI_BRAIN.md)) is a separate, independent
setting: aggro + terminator is a valid (and excellent) combination.

## True voice cloning (XTTS-v2)

For a real Arnold (or anyone), clone the voice:

1. Get a **6–30 s clean speech clip** (one speaker, minimal music/noise).
2. Upload it via **Config → Clone any voice**: name + file → `POST /api/voice/clone?name=arnold` (raw audio
   body, any common format; normalized to 24 kHz mono WAV in `data/voices/clones/arnold/ref.wav`).
3. Select engine `xtts` + voice `clone:arnold` (the upload does this automatically). Clone voices appear in
   the voice list prefixed `clone:`.

**The reference IS the voice.** XTTS reproduces everything in the clip — music beds, crowd noise, a second
speaker — as "voice character", which is what makes a clone sound mushy or noisy. Rules of thumb: solo
continuous speech (interviews/speeches beat movie scenes), 2–3 windows of ~10–25 s, no score underneath.

**Multi-reference:** every `ref*.wav` in `data/voices/clones/<name>/` (`ref.wav`, `ref2.wav`, …) is passed
to XTTS as a list of speaker clips — several distinct samples condition the voice noticeably better than
one long one.

The `arnold.wav` distributed with Oobabooga's Coqui TTS extension is a community reference clip, not a
native Coqui speaker/model. The Arnold pack uses a cleaned copy because it outperforms the previous
mixed-source cut; XTTS still does the cloning. XTTS also has no separate accent switch. For accented English,
combine a clean English identity reference with a clean native-language reference from the same speaker
(the Banderas pack uses English + Spanish references).

**`scripts/make_clone_ref.py`** makes the sourcing workflow repeatable (yt-dlp + Whisper + ffmpeg cleanup:
high-pass, `afftdn` denoise, loudness-normalize, resample to 24 kHz mono):

```sh
python scripts/make_clone_ref.py transcribe <youtube-id-or-file>     # find clean solo windows
python scripts/make_clone_ref.py cut arnold <source> 41.5-64.9       # -> clones/arnold/ref.wav
python scripts/make_clone_ref.py cut arnold <source> 71.1-88 --extra # -> ref2.wav (multi-ref)
python scripts/make_clone_ref.py test arnold "Come with me if you want to live."
```

(`cut` without `--extra` replaces ALL existing refs for that name, so stale noisy material can't linger.)
If a clone just doesn't convince, delete `data/voices/clones/<name>/` — the persona pack automatically
reverts to its Piper + FX approximation (`clone_voice` becomes empty in the catalog).

Synthesis runs on the GPU eyes service — install the backend there: `pip install coqui-tts` in the eyes
venv (`VLM_XTTS_MODEL` overrides the model; first use downloads ~2 GB, lazy-loaded so the VLM is
unaffected until you clone). Fail-soft everywhere: if the service is down or coqui-tts is missing, the
endpoint 503s and talkback falls back to Piper — the robot never goes mute. Talk gating is unchanged:
every utterance still flows through `SpeechService` → `safety.check_say`.

## Latency: off-loop synthesis + sentence streaming

`SpeechService.speak()` renders TTS in a worker thread (`asyncio.to_thread`) so Piper/ffmpeg never stall
the brain's event loop. Long replies are **sentence-streamed**: the reply is split at sentence boundaries
(`split_sentences` in [autobot/brain/speech.py](../autobot/brain/speech.py)), the first chunk starts
playing as soon as IT is rendered, and later chunks render while the previous one plays and queue behind
it on the publish track. Time-to-first-word drops from whole-reply synth time to first-sentence synth
time. The echo gate spans the whole reply (extended per chunk, hard-capped rolling window) and a barge-in
cancels every queued chunk via one canceller.

## Install Piper

- Binary: download `piper` from <https://github.com/rhasspy/piper/releases> and put it on your PATH (or
  drop it in `data/tools/piper/`), or
- pip: `pip install piper-tts` (provides the `piper` command).

If `piper` isn't found or no `.onnx` voice is present, FreeBo automatically falls back to the OS voice, so
talkback always works.
