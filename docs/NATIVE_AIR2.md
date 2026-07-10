# FreeBo — Native EBO Air 2 link (`air2_native`)

The Air 2 is a **cloud** robot: control = Agora **RTM**, media = Agora **RTC**. `air2_native` runs BOTH
server-side with **no browser**:

```
Air2NativeLink (autobot/robot/air2_native_link.py)
 ├─ control  → RtmNode (autobot/robot/rtm_node.py)  → scripts/rtm_sidecar.js  (real Agora RTM SDK, headless Node)
 └─ media    → AgoraNativeReceiver (autobot/robot/agora_native.py, aiortc) → MediaHub → UI / brain(VLM) / VSLAM / STT
```

One cloud session (EboCloud.create_session) feeds both halves; a shared provider re-mints it (cached ~180s).

## Smart behavior (the decision policy)

`vlm_service.decide` is mode-aware and goal-directed, not random forward/turn:
- **Explore:** FORWARD is primary (make progress through open space); only when blocked does it turn,
  preferring a detected doorway/opening, with a periodic look-around. Forward-primary is what prevents the
  spin-in-place failure mode.
- **Command (directive):** detects the target ("do you see <directive>?"), turns toward it / advances to
  pursue; scans when it can't see it.
- **Conversational:** holds position, only rotates to keep the person centered.
- **People:** approaches & greets — turns toward the person, advances when centered, happy eyes.
- **Speech is in-character:** moondream is prompted as `{robot_name}, {persona}` so spoken lines fit the
  personality (junk like the on-screen "EBO" text is filtered). Speech only on describe/heard cycles so the
  drive loop stays fast.
- **Memory:** notable sightings (people) + periodic observations are logged to `Memory` so FreeBo builds a
  sense of its space over time.

## Brain (modular, light — runs on a potato)

MiniCPM-o omni was removed: 8B, and loading even 4-bit materialized the **16 GB fp16 in RAM** → with 32 GB
RAM the box thrashed and crashed. The brain is now modular:

- **See:** `scripts/vlm_service.py` — MiniCPM-V 4.6 (a Qwen3.5 hybrid, ~2.6 GB VRAM) at `AUTOBOT_VLM_URL`.
  `/vlm/decide` has two paths: a **fast nav** path (ACTION+EYES only, ~1.2s warm on an RTX 3090) used for
  ordinary roaming cycles, and a **full reasoned** path (SEE/THINK/ACTION/EYES, ~4.5s) used when
  `describe=true`, `mode=command`, or speech was heard — i.e. the cycles where the brain actually speaks/logs
  the reasoning. Run the service on its dedicated venv via `scripts/run_vlm.ps1` (see "VLM service env").
- **Hear:** faster-whisper (`AudioSink` on the MediaHub → `brain.feed_speech`).
- **Speak:** Piper (`autobot/brain/tts.py`). UI plays the WAV (`speech` WS event). Robot-speaker output goes
  through the native RTC audio publisher (G.711 A-law; see "Talkback" below).
- **Decide:** `AgentBrain._reason_vlm` — frame → moondream → drive/eyes; mode + toggles + safety enforced.

`.env`: `AUTOBOT_AI_PROVIDER=vlm`, `AUTOBOT_VLM_URL=http://127.0.0.1:8360`, `AUTOBOT_ROBOT_LINK=air2_native`.

## Lifecycle — the "drops motion control regularly" bug (root cause + fix)

Symptom: motion control dies after a while; a manual command / moving the robot seemed to revive it.
Root cause: **orphaned `rtm_sidecar` node processes**. Force-killing `python -m autobot` (or any unclean stop)
orphans the Node sidecar, which STAYS logged into RTM. Each restart added another — N sidecars all logged in
with the **same RTM uid** → uid conflict → every `sendMessageToPeer` fails `Error 102 (NOT_LOGGED_IN)` while
receive still works (so telemetry flowed but drives died).

Fixes (DO NOT REGRESS):
- `RtmNode._kill_stale_sidecars()` runs BEFORE spawning — kills any existing `rtm_sidecar` node procs (psutil,
  OS fallback). Guarantees exactly ONE logged-in controller.
- Sidecar single-flight `connect()` guard + clean `teardown()` (logout + removeAllListeners + clearDrive).
- Re-login ONLY on a TERMINAL `ABORTED` state or SUSTAINED send failures (≥6), heavily throttled (12s).
  Do NOT re-provision on the normal `CONNECTING/LOGIN`/`RECONNECTING` states — that spirals into overlapping
  logins (the exact thing that caused the conflict). 102 = our login; recover with a FRESH session.
- After `login()`, wait for the CONNECTED state before the first sends (avoids a startup 102 burst).

Verified: single sidecar, `connected=True` held steady, 0 new send errors over a multi-minute window.

A second lifecycle killer (same symptom, different cause): the sidecar was spawned with `text=True` but no
explicit encoding, so Python decoded its stdout with the Windows locale codec (cp1252). A robot telemetry
byte cp1252 can't map (seen live: `0x90`) raised `UnicodeDecodeError` inside the stdout reader thread —
crashing `_serve`, killing + respawning the sidecar every ~17s. Every respawn re-logged into RTM and reset
telemetry, so `status_age` never stayed under the freshness budget → permanent "stale telemetry" motion
block (and the sidecar always looked freshly-latched → `synchronized=false`). Fix (DO NOT REGRESS): the
`subprocess.Popen` in `RtmNode._serve` pins `encoding="utf-8", errors="replace"` — Node emits UTF-8, and a
garbled byte must be cosmetic, never fatal.

## Control protocol (RTM) — KEEPALIVE IS REQUIRED, not reconnect

The robot drops the control session without a steady heartbeat. The sidecar (`rtm_sidecar.js`) sends:

- `101005` keepalive **every 2 s** (the control-plane heartbeat — do NOT remove),
- `101003` controller-login + `103045` avoid **every 30 s**,
- `101007` drive: **sustained** (resent every 200 ms for the move duration), because the robot has a drive
  deadman — a single frame barely twitches. Forward = negative `ly`; scale to ±100; `rx` = turn.

Drive speed IS graded: `ly`/`rx` magnitude (0..1) × 100, clamped to `config.max_speed` by the safety floor.

**Control suppresses the robot's autonomy.** While we hold the keepalive (101005) heartbeat, the robot stays
in remote-controlled mode and will NOT run its onboard low-battery return-to-dock — it'll drain out on the
floor. To hand control back: `release` (stop the heartbeat, stay logged in for telemetry) / `resume` (re-claim).
Because of this, **`dock` on the Air 2 native link ALWAYS means dock + release** (`dock_release` / `go_home`
are aliases): every dock request — AI tool, voice HOME, UI, autodock — hands control back so onboard docking
actually runs; the brain is parked in "dock mode" (no AI motion) meanwhile. `undock` is a ticketed short
forward pulse (~0.6 s at ly=0.5, self-zeroing) off the pad; the recharge-resume manager in `server.py` uses
`connection("start")` + `undock` when battery ≥ `resume_pct` to hand the floor back to the brain. NOTE: a
dead robot (0%) can't move regardless — release won't help at 0%; it must be charged manually. Edge case: a
token-expiry reconnect re-claims control via `startControlCadence()` — fine in normal use, but if it preempts
an in-progress go-home, the autodock manager re-sends `go_home` on its retry cadence (~2 min).

`autodock_pct` is synchronized to firmware `lowBatteryPercentage` through typed RTM settings command 103011
and confirmed from the next 101028 settings message. If confirmation fails, the app keeps enforcing its own
threshold and reports `battery_threshold.status=degraded`; it never falsely reports synchronization.
Dock mode is a hard AI/executor gate from threshold crossing through charging. Camera, mic, STT, TTS and
addressed reasoning stay live. An explicit user movement may reclaim control for a bounded 60-second lease;
all normal clamps/deadman/STOP rules still apply, and low battery re-releases control when the lease expires.

## Media plane (RTC) — stall watchdog (fixes "had to sleep/wake")

ICE consent (aioice STUN) can fail mid-session (`TransactionTimeout`); the media silently dies and the brain
goes blind → motion stops. The receiver runs a **frame-stall watchdog**: if no decoded frame for ~6 s it
tears down and `_run_forever` rejoins automatically — no manual sleep/wake.

White / grey / distorted frames are **packet-loss corruption**: an H265 access unit decoded with a missing
RTP packet produces garbage. The receiver now:
- tracks RTP sequence numbers per SSRC and **drops an access unit if a packet gap occurred inside it**,
- **skips frames until the first keyframe** (decoding P-frames with no I-reference = garbage),
- **re-gates after loss**: a dropped AU breaks the decoder's reference chain, so decoding the FOLLOWING
  complete P-frames still yields grey macroblock soup until the next IRAP. On loss the receiver clears the
  keyframe gate and recreates that SSRC's decoder, dropping P-frames until a fresh keyframe arrives
  (`frames_dropped_awaiting_kf`, `loss_regate_count`). If no keyframe lands within ~8 s it forces the rejoin
  path (fresh GOP),
- **quality-gates decoded frames** (belt-and-braces): a cheap corruption check (fraction of flat,
  chroma-neutral, mid-grey 8-px blocks on a 96x72 downscale) tags `VideoFrame.degraded`. Degraded frames
  still count for stream liveness, but `MediaHub.latest_sample()` / `latest_video_jpeg()` keep serving the
  last GOOD frame (whose age honestly grows, which is exactly what the brain's stale-video guard should
  see), and the looming reflex + SLAM skip them — captioning, motion evidence and the UI never consume
  garbage. Episodes are journaled as `vision.frame_degraded` (debounced).

## Telemetry — robot pushes COMPRESSED RAW RTM messages (this is the gotcha)

The robot streams status ~1-2/s over **RTM peer messages**, but as **RAW (binary) messages, zlib/deflate
compressed** — so `message.text` is EMPTY. The sidecar must read `message.rawMessage`, inflate it, then JSON
parse (`rtm_sidecar.js::_msgText`). Decoded payloads (verified live):

Full inbound telemetry id catalog (decoded live; the robot pushes only these three, ~1-2/s):
- `id 101004` — device info (model, sn, mac, wifiSsid, ip, fw versions).
- `id 101026` — **status**: `data.battery = {level, percentage, chargeStatus}` (battery is NESTED — parse
  `data.battery.percentage`, not `data.percentage`), `sdcard`, `status{liveStatus, laserStatus, isVideoRecording}`.
- `id 101028` — **settings**: `moveSpeed`, `moveMode`, `lowBatteryPercentage`, `avoidobstacle`, volumes, etc.
  Only appears AFTER we send `101027` (subscribe/ack) on connect — without that the robot withholds it.

### 6-axis IMU — NOT in the Air 2 cloud stream (verified)
Exhaustively mapped (incl. the `101027` subscribe that unlocks the extended stream): the Air 2 pushes only
the 3 ids above. There is **no raw accel/gyro (6-axis IMU)** in its cloud telemetry — it's used internally
(self-righting/avoidance) but not exposed. The 6-axis IMU exists on the **EBO SE over LAN MAVLink** only
(`eboproto`: `RAW_IMU` msgid 27 ax/ay/az, `ATTITUDE` msgid 30 roll/pitch/yaw). `parsePeer` already extracts
`imu`/`gyro`/`tof`/`touch` if a future firmware id emits them.

`/api/debug/rtm` dumps rtm connectivity + recent raw decoded payloads + parsed telemetry — use it to map more
fields (IMU/TOF live on other ids; extend `parsePeer` as they're identified).

## LAN probe — the Air 2 has NO local surface (verified, can't "be the cloud")

Full `nmap` of the robot (`192.168.1.33`, mac `a8:b5:8e:93:b3:29`) on the LAN:
- **All 65535 TCP ports CLOSED** (RST, not filtered) — the robot listens on **zero** TCP. No RTSP, no HTTP,
  no ONVIF, no UPnP, no local API.
- **UDP** top-150: only no-response (`open|filtered`) + ephemeral high ports (its outbound RTC/P2P source
  ports). No inbound UDP *service* to talk to.

So the Air 2 is a **purely outbound cloud client** with no inbound LAN interface. "Being the cloud server"
locally is **not feasible** on this model:
- Control + media ride **Agora's proprietary, encrypted, authenticated RTC/RTM network** (the robot resolves
  `*.agora.io` + Agora's AP lookup and speaks Agora's closed gateway protocol). We cannot reimplement or
  impersonate Agora locally; redirecting its DNS just breaks the connection.
- Enabot's bootstrap is **signed HTTPS REST**; even MITM'd it only yields Agora tokens — which we already
  capture via the collector, so we mint sessions ourselves.
- TUTK/Kalay LAN control (the SE's local path) is **closed on the Air 2**: `avClientStartEx` → `-20015`.

What we already do is therefore the only viable path: **join the same Agora channel as a peer** (captured
creds + a minted session) so we ARE the controller via the cloud relay. True offline/local control is a
property of the **EBO SE** (LAN MAVLink over TUTK), not the Air 2. The only realistic "less cloud" gain on
Air 2 is Agora **LAN P2P for the media leg** (signaling still cloud) — a latency/bandwidth win, not offline.

Battery/charge now flow end-to-end (verified: `battery:73, charge:0`). NOT in the cloud REST (`robots/robot`
has only machine/agora/tutk info). The gateway signaling WS carries only `on_p2p_ok` + stream announcements,
NOT telemetry.

## Talkback (robot speaker) — native RTC publish ✅

The robot plays audio published into the Agora **RTC** call by any broadcaster. Native (`air2_native`)
publishes server-side and **works on hardware** (confirmed audible from the robot speaker). Reverse-engineered
from the EBO app's own bytecode (`com.enabot.lib_device.agora.f.j`), not guessed:

- **Codec:** G.711 **A-law (PCMA), payload type 8**. The app pins audio to the G.711 family
  (`che.audio.codec_unfallback:[0,8,9]`, `che.audio.custom_payload_type:8`); the Air 2 announces its own mic
  as pt 8. We publish PCMA pt 8 to match.
- **Role:** the join is a **broadcaster** (`role:"host"`, LIVE_BROADCASTING-equivalent). The robot plays any
  broadcaster's published audio once intercom is on — there is no special publish trick, just publish + enable.
- **Wire path:**
  1. `build_rtp_capabilities()` always adds a PCMA **send** codec to the join `ortc.rtpCapabilities` (without a
     declared send codec the gateway drops our RTP). Silence publishing sustains the mic even when talkback is off.
  2. On the first clip, `Air2NativeLink._open_call_mode()` replays the app's exact handshake:
     RTM **`102001 {open:1}`** (open audio session) → wait → **`102003 {open:1}`** (intercom app→robot ON).
  3. `AgoraNativeReceiver._send_publish_offer()` sends the gateway `publish` offer
     (`{state:"offer", ortc:[{stream_type:"audio", ssrcs:[{ssrcId}]}]}`) so our SSRC is registered, then the
     publish loop streams 20 ms G.711 A-law RTP (silence keepalive + queued TTS).
- Every PCMA payload is exactly 160 bytes, speech talkspurts set the RTP marker, and transmission uses a
  monotonic 20 ms deadline instead of accumulating `sleep(0.02)` drift. PCMA payload type 8 is the verified
  robot format; Opus support in the helper is experimental and is not used for robot playback.
- The brain/web render the WAV and call `Air2NativeLink.publish_speech(wav)` (TTS stays out of the robot
  layer). Audible talkback is gated by **`AUTOBOT_AIR2_NATIVE_TALK=1`**; the silence keepalive is not.
- Standalone check: `python scripts/play_on_robot.py [clip.wav]` (defaults to a test tone).

**Session-loop robustness (the bug that hid this):** a single bad/unexpected signaling frame must never drop
the RTC session. The hold-open loop now splits *recv* (connection errors → rejoin) from *per-message
processing* (errors logged + skipped). Teardown also sends an explicit gateway **`leave`** and swaps the RTP
tap for an **async** no-op (a sync no-op crashes aiortc's `await`-ed handler) so retired sessions don't zombie
the robot's viewer slot or feed frames into the next session.

## Diagnostics endpoints (added for the self-test)

- `GET /api/telemetry` — live telemetry mirror (now includes `video_frames` + `audio_frames`).
- `GET /api/diag/heard` — recent STT transcripts (proves the hear path end to end).
- `GET /api/selftest` — runs the live capability self-test in-process and returns a JSON report.

## Status

| Capability | State |
|---|---|
| Native RTM drive/eyes/dock | ✅ |
| Native RTC video decode (H265) | ✅ |
| Smooth roaming (fast nav + sustained drive) | ✅ |
| Media stall auto-recovery | ✅ (watchdog) |
| Corrupt-frame suppression | ✅ |
| Hear (whisper) | ✅ wired (needs robot audio stream) |
| Speak in UI (Piper) | ✅ |
| Speak on robot speaker (RTC publish) | ✅ confirmed audible (G.711 A-law pt8 broadcaster publish + 102001/102003 + publish offer — `AUTOBOT_AIR2_NATIVE_TALK=1`) |
| Closed-loop motion confirmation (frame-diff + VSLAM) | ✅ (`confirm_motion`) |
| Live capability self-test | ✅ (`scripts/robot_selftest.py`, `/api/selftest`, UI panel) |
| Battery / charge telemetry | ✅ (RAW RTM, `data.battery.percentage`) |
| Laser(IR) / moveSpeed / moveMode / low-batt / avoid | ✅ (ids 101026/101028, wired to HUD) |
| Raw 6-axis IMU (accel/gyro) | ❌ not in Air 2 cloud stream (SE LAN-MAVLink only) |
| Anti-stuck navigation | ✅ (turn every 5th forward) |
| Stable `connected` (no OFFLINE flicker) | ✅ (RTM up OR fresh video) |
| UI shows correct brain | ✅ (`moondream2 · whisper · piper`) |

## Restart = alive (verified)
Clean `python -m autobot` restart with `AUTOBOT_ROBOT_LINK=air2_native` + `AUTOBOT_AI_PROVIDER=vlm` +
`AUTOBOT_AUTONOMY=auto`: the robot comes up roaming on its own (12 drives/20s), connection stable, telemetry
flowing, 0 errors. The vision service (`scripts/vlm_service.py`, started via `scripts/run_vlm.ps1` on the
`D:\vlm-venv` venv, port 8360) must be running — it persists across app restarts; the RTM sidecar is spawned
by the app each start.

## VLM service env (MiniCPM-V 4.6 + flash-linear-attention on Windows)

The model's `linear_attention` layers only run fast with flash-linear-attention (fla) Triton kernels, which
need a torch/triton pair where `torch.compile` works. The global Python had a broken torch 2.5.1 + triton
3.2.0 combo (fla would deadlock), so the service runs on a dedicated venv:

- `D:\vlm-venv`: torch 2.7.1+cu126, triton-windows 3.3, transformers 5.12.1, fla (`fla-core` +
  `flash-linear-attention`), torchvision, accelerate. `causal_conv1d` is intentionally absent (torch
  fallback for that cheap conv; only fla matters for speed).
- Start with `scripts/run_vlm.ps1` (sets `HF_HOME`, `TRITON_CACHE_DIR`, frees port 8360). `vlm_service.py`
  also sets `FLA_USE_CUDA_GRAPH=1` and `TRITON_CACHE_DIR`, and **warms the Triton kernels at startup** so the
  first real request is fast. First-ever kernel compile is ~90s; cached restarts are ~15s.
- Latency is decode-bound (~110 ms/tok): the eager HF generate loop fires ~9k micro-kernels/token on a
  ~1.3B model, so it's launch-bound, not linear-attention-bound (fla is already engaged; `torch.compile`
  can't graph it because fla's Triton kernels + the dynamic hybrid cache force graph breaks). Token COUNT is
  therefore the latency knob — hence the fast (ACTION+EYES, ~1.2s) vs full (SEE/THINK/ACTION/EYES, ~4.5s)
  split in `vlm_service.decide`. For sub-100 ms/tok you'd need a graphing engine (vLLM/SGLang) under WSL2.

## Phase 0 additions (listening / movement / safety)

- **Listening** is the native `AudioSink` (robot mic -> Agora RTC -> `MediaHub` -> STT), not the legacy
  `skills/voice.py` chunker. It has an **adaptive RMS noise floor** (learns only during confident silence and
  never while we're speaking; enter/exit hysteresis; clamped so it can't learn speech as noise; set a fixed
  `AUTOBOT_STT_RMS` to disable adaptation). Per-stage diagnostics: `GET /api/diag/audio`.
- **Barge-in**: STOP/QUIET and genuine conversational interruptions are detected DURING our own TTS by a
  bounded barge-in worker (the media callback
  only enqueues the newest window; STT runs off-thread). Outbound TTS is sanitized so the robot never utters a
  trigger word; self-echo is rejected against the in-flight TTS text. A confirmed critical command cancels the
  TTS clip (`Air2NativeLink.cancel_playback` — drops the clip's RTP, keeps silence so the mic/call stays
  alive), preempts the action, and stops. Gate: `AUTOBOT_BARGEIN` (default on).
- **Telemetry freshness**: `RtmNode` records the monotonic time telemetry was ACTUALLY received; the link
  exposes `telemetry_age`. The brain HOLDs motion when it exceeds `telemetry_max_age_s` (video has its own
  `video_max_age_s`). Do NOT use the response's request-time `ts` for freshness.
- **Motion** goes through the single `ActionExecutor` with sequence-aware evidence (`FrameSample.seq`) — no
  fresh frame => UNKNOWN, never a false STUCK; circuit-breaker HOLD after 2 non-progress attempts. See
  docs/MOTION.md (Phase 0 changes).

## Live-control regression fix (P0-R3)

- **Acknowledged commands (no false `ok=true`)**: `rtm_sidecar.js` emits a correlated `command_result`
  (`command_id`, `sent_to_agora`, `error`, dispatch/completion ts) for each drive/stop/eyes/dock initial send;
  `RtmNode.send_acked()` writes the command + a monotonic `command_id` and blocks (bounded) for the matching
  result. `Air2NativeLink.drive/move/stop/action(eyes)` return REAL Agora delivery (`ok == sent_to_agora`),
  never stdin-write success. `/api/debug/rtm.command_delivery` exposes last ok/fail send, last id, pending
  count, ack latency, consecutive send failures.
- **Latched E-STOP** (`SafetyFloor.estop_latched` + `control_generation`): `/api/estop` sets the latch FIRST
  (sync, before any await), bumps the generation, cancels TTS, preempts the executor, sends the sidecar
  `estop` (refuse further drive frames + zero-frame burst at 0/50/100/200 ms, drop stale-generation repeats),
  and drops to manual. `check_drive()` returns `estop_latched` for EVERY source (ai/recovery/manual/overseer)
  until `/api/estop/reset`. Reset permits motion again but does NOT re-enable autonomy.
- **Mode contract**: roaming is decided PURELY by the user-visible mode (no hidden `AUTOBOT_ACTIVE_EXPLORE`):
  `observe` (rotate-only, never roams), `explore` (actively roams: greet/patrol/cover ground), `command`,
  `conversational`. The UI `MotionReadiness` panel shows the single exact block/ready/moving reason from
  `brain.status_dict()` (`estop_latched`, `hold`, `active_action`, `video_age`, `telemetry_age`,
  `motion_block_reason`).
- **Listening indicator**: `AudioSink.audio_status()` derives an explicit state (OFF / NO MIC STREAM /
  LISTENING / HEARING SPEECH / TRANSCRIBING / HEARD / SPEAKING-ECHO-GATED / ERROR); the server emits
  `audio_status` over the WS at ~8 Hz while active (state-change immediate, ~1 Hz idle heartbeat), included in
  `hello`/`/api/state`. Header `MicIndicator` shows it with a live input meter + the last transcript.

## Frontend build (the server serves `webui/dist`, not the TS source)

After ANY UI change you MUST rebuild and test the PRODUCTION build (the running app serves `webui/dist` via
`StaticFiles`, mounting `dist/assets` and `dist/index.html` — Vite dev mode is NOT what ships):

```
cd webui && npm run build      # -> webui/dist with fresh hashed assets
```

Then hard-refresh (or restart the app) and confirm the served `dist/index.html` references the new
`assets/index-<hash>.js`. `npm run dev` (Vite) is for local iteration only.

## DO NOT REGRESS
- A `drive`/`move`/`stop` API result of `ok=true` MUST mean Agora accepted the send (`sent_to_agora`), not
  that the sidecar stdin accepted JSON. Keep `send_acked` + `command_result` correlation.
- E-STOP is a LATCH, not a one-shot: set it before awaiting, enforce it in `check_drive` for every source and
  in the sidecar (refuse drives + zero-burst + drop stale generation), and require an explicit reset.
- Do NOT reintroduce a hidden env switch that makes a selected UI mode behave differently — mode is the single
  source of truth for roaming.
- Rebuild `webui/dist` after UI changes (see above) — editing the TS source alone does not change what ships.
- Keep the `101005` 2 s keepalive and sustained drive.
- Keep the frame-stall watchdog and the keyframe-gate / seq-gap drop.
- Telemetry comes as COMPRESSED RAW RTM peer messages — read `m.rawMessage` + inflate, parse NESTED
  `data.battery.percentage`. Do NOT revert to reading `m.text` or top-level `data.percentage`.
- Keep the brain modular (no monolithic omni — it OOMs 32 GB RAM on load).
- Barge-in: do NOT cancel the Agora publish TASK to stop a clip — only invalidate the clip's frames
  (continuous silence must keep flowing or the robot stops sending its mic). `MediaHub` audio/video callbacks
  must only enqueue + return (no STT / blocking / await on the media thread).
- `snapshot()`/`latest_video_jpeg()` are LOCAL cache reads (not cloud requests); motion evidence must use
  `snapshot_sample()`/`latest_sample()` so it compares frame SEQUENCE, not a possibly-stale cached JPEG.
