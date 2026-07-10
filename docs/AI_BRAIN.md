# The AI brain

The brain is the agent loop that turns a perception of the robot into actions, using any OpenAI-compatible
vision model. It lives in `autobot/brain/`.

> Movement is a layered "nervous system": the brain emits high-level INTENTS, a closed-loop motor controller
> (the cerebellum, `autobot/brain/locomotion.py`) executes them against the camera, and a vision reflex +
> safety floor protect it. The physical motion model (deadbands, no IMU/ToF on Air 2) is documented in
> [MOTION.md](MOTION.md).

## Loop

The brain is **event-driven**, not a rigid timer. Background tasks keep a live `PerceptionBuffer` (latest
frame, scene caption, telemetry, recent speech) fresh, and a priority event queue feeds a single reasoner:
**speech/manual** (priority 0) preempt **state/touch** (1), which preempt autonomous **idle** wandering (2,
posted every `config.tick_seconds`). Each event runs one `perceive → think → act → observe` cycle.

```
Observation (telemetry + JPEG)  ─►  build messages  ─►  POST /chat/completions (tools, image)
        ▲                                                         │
        │                                                         ▼
   RobotLink  ◄── safety.py ◄── tool calls + assistant reasoning  ─►  WebSocket → UI thought stream
```

## Brain architectures (`AUTOBOT_AI_PROVIDER`)

The brain architecture is a single setting (`ai_provider`, resolved by `Settings.brain_mode()` →
`single|hybrid|vlm|omni`). `AUTOBOT_AI_PROVIDER` seeds it at startup as a deploy-time default, and the UI is
authoritative at runtime (changing the provider switches the brain without an env edit). The resolved mode and
the hybrid eyes' health show up in `/api/state` (`brain.brain_mode`, `brain.vlm_ok`). **Hybrid is the
recommended golden path** — see [MATURITY.md](MATURITY.md) §1.

There are three ways the brain can be wired:

- **single model** (`openai|openrouter|ollama|...`): one OpenAI-compatible **vision** model both sees the
  frame and decides via tool calling. Simplest; needs a model that can see images.
- **vlm** (`AUTOBOT_AI_PROVIDER=vlm`): a local vision model (`scripts/vlm_service.py`) both sees AND picks a
  move (`forward|left|right|back|stop`). Fast and fully local, but it **bypasses tools/memory/skills** — no
  curated memory, no places, no Home Assistant, no MCP.
- **hybrid — REFLEX + CORTEX** (`AUTOBOT_AI_PROVIDER=hybrid`, recommended): the two tiers are split.
  - **Perception tier (the eyes):** the eyes service (`scripts/vlm_service.py`) runs TWO models with
    strictly separated jobs. The VLM (Qwen3-VL-8B — chosen after MiniCPM-V proved spatially blind both live
    and on benchmarks) describes SEMANTICS only: `SCENE/OBJECTS/PEOPLE` (+`FOCUS`). GEOMETRY — the
    `PATHS: left=open|partial|blocked center=... right=...` and `NEAREST:` lines — is MEASURED by a
    monocular metric-depth model (Depth Anything V2 metric-indoor) over the drive-corridor band of the
    frame, in ~30 ms; when depth is up the VLM's guessed PATHS/NEAREST lines are replaced with the measured
    ones (a language model is never trusted for clearance). A whole-frame `BADFRAME` sentinel covers
    garbled/blank frames (a BADFRAME never overwrites the last good caption — the caption just goes stale,
    which correctly blocks blind forward motion). The eyes never decide a move.
  - **Fresh clearance per move (`POST /vlm/clearance`):** the midbrain navigator fetches a depth-only
    clearance for the CURRENT frame right before every roam decision (~100 ms round trip), so motion rides
    on measured, current geometry instead of a seconds-old caption; the caption path remains the fallback
    when depth is unavailable. Thresholds: `VLM_DEPTH_OPEN_M` / `VLM_DEPTH_BLOCK_M` / `VLM_DEPTH_CLOSE_M`.
  - **Cortex-steered focus:** the cortex can call `set_vision_focus("the cat")` — every subsequent perceive
    then appends a `FOCUS:` line reporting on it. Bounded + TTL'd (~4 min) so a stale goal can't steer
    perception forever. This is how "go find the cat" makes the eyes actively look for a cat.
  - **Midbrain navigator (no LLM):** routine roaming moves are chosen deterministically from the parsed
    clearance + CPU reflexes (`autobot/brain/navigator.py`); the cortex takes every `CORTEX_EVERY`-th roam
    tick for cognition/narration/memory. **Look before leaping:** a `forward` step requires a caption younger
    than ~6 s that was captured after any stuck/blocked hit (the re-look latch) — with stale/missing/BADFRAME
    vision the navigator only rotates (turning re-acquires vision). **Wall protocol:** a confirmed
    stuck/blocked forward first backs up, then turns toward the more open side, and forward stays refused
    until a genuinely fresh look arrives.
  - **Think while rolling:** on a cortex roam tick with structured `center=open`, nothing close, a fresh look
    and a previous CONFIRMED 'moved', the brain starts one forward step concurrently with the LLM call and
    joins it before any tool executes. The step goes through the same ActionExecutor -> safety -> evidence
    path and reflexes can still preempt it.
  - **Cortex tier (the thinking):** `AUTOBOT_AI_MODEL` (an OpenAI-compatible model, e.g. `qwen3:30b` via
    Ollama) runs the full tool-calling loop — memory, talking, curiosity, places, Home Assistant, MCP. It
    reads the VLM's description as its sight (text-only, so the cortex can be a fast non-vision model),
    annotated with the caption's AGE and an explicit STALE warning when it's too old to drive on.
  - **Reflex layer (no LLM):** a fast watcher stops the robot the instant the ToF/IR sensor reports an
    obstacle closer than `AUTOBOT_REFLEX_STOP_CM`, then arms a "turn, don't push forward" hint for the next
    cortex decision. Still routed through `safety.py`; complements the native deadman watchdog. The camera
    looming reflex ignores frames flagged `degraded` by the receiver's corruption gate (see
    [NATIVE_AIR2.md](NATIVE_AIR2.md)).
  - **Fail-soft eyes:** if the VLM service goes unreachable while hybrid is selected, the brain logs once and
    falls back to single-model perception (the cortex sees the camera frame directly) until the service
    returns — it never goes blind or stalls.

**One-command bringup (hybrid).** Start the VLM "eyes" service, then point the app at hybrid:

```bash
# 1) the eyes (separate GPU box or the same machine) — serves /vlm/perceive on :8360
python scripts/vlm_service.py            # or: scripts/run_vlm.ps1   (VLM_MODEL overrides the model)

# 2) the app, in hybrid mode (cortex = a fast OpenAI-compatible tool model)
AUTOBOT_AI_PROVIDER=hybrid AUTOBOT_VLM_URL=http://<eyes-host>:8360 \
AUTOBOT_AI_BASE_URL=http://localhost:11434/v1 AUTOBOT_AI_MODEL=qwen2.5:7b python -m autobot
```

```
camera/mic ─► VLM /vlm/perceive (eyes) ─┐
telemetry (battery, ToF, IMU, pose) ────┤─► CORTEX (tool-calling LLM) ─► safety.py ─► RobotLink
memory + curiosity + spatial coverage ──┘        ▲ ToF reflex (non-LLM stop/turn) ──┘
```

## Provider configuration (provider-agnostic)

Set in the UI or `.env`:

- `AUTOBOT_AI_BASE_URL` — e.g. `https://api.openai.com/v1`, `http://localhost:11434/v1` (Ollama),
  `http://localhost:1234/v1` (LM Studio), OpenRouter, a Gemini OpenAI-compat shim, etc.
- `AUTOBOT_AI_API_KEY` — provider key (blank for most local servers).
- `AUTOBOT_AI_MODEL` — e.g. `gpt-4o`, `llama3.2-vision`, `qwen2.5-vl`, ...

The client (`providers/openai_compatible.py`) only assumes Chat Completions with `tools`/`tool_choice` and
image content parts. If the endpoint can't do vision, the brain still runs on telemetry text and says so in
the UI. If it can't do tool calling, the brain falls back to parsing a strict JSON action from the text.

## Skills + tools (the action contract — `autobot/brain/skills/`)

Capabilities are `Skill`s composed by the `SkillRegistry`. Each tool has an **authority** (`anyone` or
`owner`); `owner` tools are gated by the obedience policy (see Identity below) before the handler's own
safety clamps run. Adding a capability = add/extend a skill + its authority + a `safety.py` rule (if it
moves anything) + a row below.

| skill | tool | args | authority / safety |
|-------|------|------|--------------------|
| core | `drive` | `direction` or `{ly,rx}`, `speed`, `duration` | owner; clamped to `max_speed`, duration capped |
| core | `stop` | — | anyone; always allowed |
| core | `look` | — | anyone; fresh snapshot next turn |
| core | `set_vision_focus` | `text` | anyone; bounded + TTL'd hint forwarded to the VLM eyes |
| core | `say` | `text` | anyone; dropped unless `talk_enabled` |
| core | `set_eyes` | `animation` | anyone |
| core | `set_toggle` | `feature`∈{night,avoid,fall,patrol,eyes}, `on` | owner |
| core | `dock`/`undock`/`wake`/`sleep` | — | owner |
| core | `wait` | `seconds` | anyone; capped |
| memory | `remember`/`recall`/`forget` | `text`/`query` | anyone |
| recognition | `note_sighting` | `label`,`kind`,`detail` | anyone |
| recognition | `who_do_you_see` | — | anyone |
| recognition | `enroll_face` | `name` | owner (pairing) — only if `face_recognition` installed |
| home_assistant | `list_entities` | `domain?`,`search?` | anyone — only if HASS configured |
| home_assistant | `get_state` | `entity_id` | anyone — only if HASS configured |
| home_assistant | `home_assistant` | `entity_id`,`action`,`data?` | owner — on/off/toggle (+ brightness/color) |
| home_assistant | `ha_service` | `domain`,`service`,`entity_id?`,`data?` | owner — any service (scenes/scripts/climate) |
| mcp | `mcp_<server>_<tool>` | (per MCP tool) | per-server (`authority`); only if `AUTOBOT_MCP_SERVERS` + `mcp` installed |
| places | `save_place`/`go_to_place`/`where_am_i`/`remember_thing`/`where_is`/`list_places` | varies | go_to_place takes safety-clamped steps; owner for save/goto |
| games | `play_game` | `game`∈{hide_and_seek,red_light_green_light}, `player?` | anyone; NO new motion path — sets command mode + directive + vision focus (ordinary pursue motion) |
| games | `stop_game` | — | anyone; back to conversational, clears directive/focus |

## Memory (`memory.py`)

Persistent across restarts under `AUTOBOT_MEMORY_DIR` (default `data/memory/`): long-term `facts.json`
(written atomically), append-only `daily/<date>.jsonl`, and `sightings.jsonl` (both roll over to a `.1`
backup past `AUTOBOT_LOG_MAX_BYTES`). A compact summary is injected into the system prompt each tick, and
`remember`/`recall`/`forget` let the model curate it. `recall` uses keyword scoring by default, or
**semantic embedding similarity** when `AUTOBOT_EMBED_MODEL` is set (OpenAI-compatible `/embeddings`, e.g.
`nomic-embed-text` on Ollama; fail-soft back to keyword). The daily summarizer distills `facts.json` with
the heavy model and prunes daily notes older than `AUTOBOT_DAILY_KEEP_DAYS`. The UI **Memory** tab browses
facts/sightings/notes and can distill, forget, or wipe. On the `vlm` brain path, auto-remembered scene
observations are novelty-gated (via the curiosity signal) so a slowly changing view doesn't spam memory.

## Persona, name, and the addressing gate

`config.py` holds `robot_name`, `persona`, `owner_name`, and two toggles. The name + persona go into the
system prompt. `require_name`: when on, spoken audio is only acted on if it contains the robot's name (UI
chat is always treated as directly addressed). This is how it "only responds to its name".

## Personality presets (`personality.py`)

`config.personality` selects HOW the robot talks, layered ON TOP of `persona` (WHO it is):

- **friendly** (default) — the current warm companion voice, no style delta.
- **bubbly** — extra enthusiastic, exclamation-heavy, narrates its little discoveries.
- **aggro** — grumpy and foul-mouthed (swears at walls it bumps into, complains theatrically) but still
  loyal and compliant. Insults obstacles, never people.
- **terminator** — blunt, literal, calmly menacing; deadpan action-movie one-liners.
- **butler** — impeccably polite, dry British wit; "sir"/"madam"; never flustered.
- **hal** — serene ship's-computer calm with a hint of quiet menace (but always compliant).
- **samantha** — warm, curious, affectionate; conversational and human.
- **suave** — flamboyant Spanish-flavored charm; everything is a magnificent quest.

Each preset carries a `STYLE:` block that reaches EVERY brain variant: injected into the cortex system
prompt (rebuilt every tick, so switching is instant), sent along with `persona` to the VLM brain's
`/vlm/decide` (both the heard-reply and the reasoned SEE/THINK prompts) and `/vlm/observe`, and swapped
in for the omni variant's default "curious, friendly" line — so the character holds no matter which brain
is thinking. The eyes service caps `persona` at 600 chars and `style` at 500 (pack personas are 300–400
chars and arrive whole). Presets also carry **event barks**: deterministic one-liners for `bump`/`stuck`/`undock`/
`low_battery`/`greeting` spoken WITHOUT an LLM round-trip when something physical happens (aggro: "oh for
fuck's sake, a wall"). Barks route through the same `_speak` path as everything else — the talk toggle and
QUIET gating still apply — and a `Barker` rate limiter (one bark per ~20s, ~45s per event type) keeps a
wall-grinding session from chain-swearing. Switch from the UI (Config → Personality), by voice/console
("be aggro" / "be jarvis" / "be the terminator" / "be nice" — owner-gated intents), or
`AUTOBOT_PERSONALITY`. The valid names come from `PERSONALITY_NAMES` in `config.py` and are served to the
UI via `/api/state` (`personalities`), so the dropdown never needs a UI change. Independent of `voice_fx`
(see [VOICES.md](VOICES.md)): aggro + terminator stacks.

**Persona packs (`personas.py`)**: one-click character bundles served via `/api/state` (`personas`) —
each pairs a Piper voice + FX chain (`tts.CHARACTER_PRESETS`) with a personality preset and a persona
text (Arnold, Jarvis, HAL, Samantha, Banderas). The UI's Config → Personas section applies a pack as a
single settings PATCH of `{voice, voice_fx, personality, persona}` (downloading the base voice first if
missing); every field remains individually adjustable afterward. See [VOICES.md](VOICES.md).

## Charge ownership and explicit breakout

A user command that needs motion no longer dies against the "resting" gate while the robot is parked on
the dock. `agent._break_from_dock` re-takes the controller (`connection start` — `go_home` released it),
pulses off the pads (`undock`), lifts dock mode and clears any leftover circuit-breaker HOLD, so the very
next decision can drive. An ordinary cortex `undock` still refuses at/below
`max(autodock_pct + 10, 25)`%% (override: `AUTOBOT_MIN_UNDOCK_PCT`), but an explicit spoken/UI movement
gets a bounded 60-second ownership lease even when low. The lease never bypasses STOP, deadman, speed,
duration, calibration, or freshness gates; when it expires, low battery dispatches go-home again. Wired
three ways: the EXPLORE/COME/FOLLOW/BACK_UP voice intents call it directly; the cortex keeps the
`undock` tool available while docked (previously ALL motion tools were stripped, so a docked robot had no
physical way to obey "go find the cat") and is prompted to undock-first on request; the `undock` tool
itself routes through the same helper. The autodock manager re-dispatches go-home normally if the battery
later drains to `autodock_pct` mid-task.

## Identity + owner authority (`identity.py`)

`obey_owner_only`: when on, `owner`-authority tools only run if the owner is present (recognized by the
recognition skill), the dashboard owner, or within a live approval window. Otherwise the robot "asks its
maker" — it raises a pending approval the owner resolves via `/api/approve` (UI buttons), which opens a
short window. Pairing = `enroll_face` the owner so the robot recognizes them on sight. With no face
recognizer running, the dashboard is trusted as the owner (single-user dev stays usable).

## Voice in (`skills/voice.py`) + recognition (`skills/recognition.py`)

Optional, graceful. Voice taps the robot mic, transcribes ~2.5s windows with `faster-whisper`/`whisper`
(if installed), and writes the transcript to `ctx.heard` → the agent surfaces addressed speech to the
model. Recognition runs face detection/matching on each frame (if `face_recognition` is installed),
updating who's present and logging sightings to memory; without it, `note_sighting` still lets the vision
model remember what it sees.

On the native Air 2, the production speech path is `AgoraNativeReceiver → MediaHub → AudioSink →
feed_speech`; `skills/voice.py` is the optional legacy path. `Hello Robot` opens a 45-second conversational
turn window. Follow-ups in that window do not need the name, but are labeled conversation candidates: the
cortex/VLM responds only when they plausibly continue the exchange and ignores unrelated room speech. A
robot reply refreshes the window; after expiry the normal name/imperative rule returns. Genuine non-self-echo
barge-in cancels TTS and enters this same path.

## System prompt

`agent.py` builds a system prompt that:

- explains the robot (two-wheel EBO, what it can sense/do),
- states the safety rules the model should respect (it is also enforced mechanically),
- instructs the model to *think out loud briefly* then call tools,
- gives the current goal (user-set in the UI, e.g. "explore the room and describe what you see").

## Behavior — when it roams vs observes (`behavior.py`)

The brain does NOT drive every tick. A `BehaviorController` picks a movement **scope** each cycle that the
safety floor hard-enforces: `roam` (drive freely), `adjust` (rotate in place only — no translation), or
`hold` (no AI motion). The default is OBSERVE (`adjust`): it stays put, looks around, and comments. Roaming
only unlocks for a reason:

- it sees a person -> GREET (approach + greet by name),
- it's been idle `AUTOBOT_IDLE_PATROL_SECONDS` -> PATROL (a short look around for anything noteworthy — open
  doors/windows, messes, people/pets — then settle),
- `mode == command` with a directive -> PURSUE, `mode == conversational` -> CONVERSE (adjust),
- a voice order set an override (explore / come here / go home / stop).

`mode == explore` is the "alive at home" companion mode that runs this whole state machine (it does NOT mean
drive constantly). The chosen intent is injected into the prompt as a "RIGHT NOW" line, and `safety.set_scope`
makes it mechanical. Knobs: `AUTOBOT_IDLE_PATROL_SECONDS`, `AUTOBOT_PATROL_SECONDS`, `AUTOBOT_GREET_SECONDS`.

## Voice commands — always respected + adaptive (`commands.py`)

A fast keyword/phrase matcher catches the critical spoken orders instantly (preempting wandering), while the
cortex LLM handles paraphrases via the `behavior` skill tools (`set_mode`, `stay`, `come_here`, `be_quiet`):

- STOP / QUIET / SLEEP / SPEAK_UP / BACK_UP — always honored (even from a non-owner).
- GREET ("hello robot" / "hey \<name\>") — always honored: an instant in-character greeting bark (no LLM
  round-trip) + happy eyes, then `conversational` mode so the robot keeps facing the speaker and chats.
  Matched LAST so "hey robot, stop" is a STOP, not a greeting. Speech + rotate-only — never roaming motion.
- GO EXPLORE / GO HOME (dock) / COME HERE — owner-gated when `obey_owner_only` is on.
- FOLLOW ("follow me" / "follow the cat") — owner-gated: `command` mode with a pursue directive + a
  `set_vision_focus` on the target, reusing the existing pursue machinery (scope/safety unchanged).
- BE AGGRO / BE BUBBLY / BE NICE / BE THE TERMINATOR / BE JARVIS / BE HAL / BE SAMANTHA / BE SUAVE —
  personality switch (owner-gated); acknowledged in the NEW voice.
  EXPLORE/COME/FOLLOW also break the robot off the charger first when it's docked with a healthy battery
  (see "Charge breakout" above).

Matched orders post a high-priority `command` event handled by `agent._apply_command`; STOP also fires an
immediate stop. STOP/QUIET use a hold scope / `safety.set_quiet`; SLEEP triggers go-dark.

**Overheard vs typed** (July 9): typed/dashboard input uses the full matcher (`match`). MIC speech uses
`match_spoken`, which only treats an utterance as a command when it contains the robot's name or is a short
imperative (≤4 words) — ambient household talk ("stay right there!" yelled at the cat) is full of trigger
words, and a false STOP is a persisted master inhibit. The prompt likewise marks mic speech as OVERHEARD so
the cortex doesn't `stay`/`stop` on chatter that wasn't directed at the robot. EXPLORE/COME (voice or the
`set_mode`/`come_here` tools) also clear a leftover circuit-breaker HOLD — a fresh movement order is fresh
authorization.

## Games (`skills/games.py`)

The robot plays games two ways. **Conversational games** (20 questions, riddles, trivia) need no tool —
a prompt fragment tells the cortex to just play along in chat. **Physical games** go through `play_game`
(authority `anyone`): the tool speaks the kickoff line through the unified speech path (the hide-and-seek
countdown IS the head start — command mode arms only after it finishes), then sets `command` mode with the
game's rules as the directive plus a `set_vision_focus` on the target. Seeking is therefore ordinary
pursue motion — behavior scope, executor clamps, and the safety floor are untouched (see
[SAFETY.md](SAFETY.md)). `stop_game` returns to conversational mode and clears the directive/focus.

## Curiosity & spatial coverage (`curiosity.py`)

So the robot doesn't roam in circles or narrate the same wall, a curiosity signal tracks **scene novelty**
(how different the current VLM scene description is from recent ones) and **action repetition**, plus a coarse
**visited-cell grid** fed by the VSLAM pose. When it's "bored" (the view stops changing) or repeating a move,
it injects a nudge into the cortex prompt ("go somewhere new — less-explored space is to your left"). It also
novelty-gates the `vlm` path's auto-remember so a slowly changing view doesn't spam memory.

## Tasks / scheduling (`tasks.py` + `tasks` skill)

The robot can schedule things for itself: one-shot reminders (`in_seconds`), daily routines (`daily_time`
"HH:MM"), or repeats (`every_seconds`), stored in `data/tasks.json`. The brain's `_scheduler_loop` fires due
tasks by injecting their text as a high-priority directive (`feed_task`), so the robot reasons and acts on
them through the normal safety floor. Manage via the `add_task`/`list_tasks`/`cancel_task` tools or the UI
Tasks panel (`/api/tasks*`).

## Autonomy modes

- `manual` — loop paused; only UI manual controls move the robot.
- `assist` — loop runs on triggers (speech/step/state), no autonomous idle wandering; actions execute.
- `auto` — full autonomy: idle-wanders every `tick_seconds` plus all triggers.

The user sets autonomy, goal, `max_speed`, and `talk_enabled` in the UI. The **AI cannot change these**.

**Go dark (Sleep):** `POST /api/sleep` is a single kill switch — it stops the robot, sets `asleep=true` +
`autonomy=manual`, and pauses the link (`connection("stop")`: release control + drop inbound media to the
hub, session kept warm). While dark, all brain loops idle, `feed_speech`/`tick`/`chat` and manual
drive/say are refused, and STT/captioner/SLAM get no frames. Wake (`/api/sleep {on:false}`) reverses it and
restores the prior autonomy. See docs/SAFETY.md.

**Overseer puppet mode (`config.overseer`):** orthogonal to autonomy. The brain keeps perceiving/thinking,
but `OverseerGate` (`autobot/robot/overseer_gate.py`) intercepts every robot-affecting call it makes —
recording it as a *proposal* and returning a synthetic OK so the brain "thinks" it acted while nothing
reaches the robot. A human/agent overseer reads the brain's intent + live state via `GET /api/overseer/state`
and drives the real robot via `POST /api/overseer/act` (clamped, `source="overseer"`). Used to study and
calibrate movement without the dumb brain crashing the robot. Off = transparent passthrough. See
docs/SAFETY.md.

## Hardware-free development

Set `AUTOBOT_ROBOT_LINK=mock` and run `python -m autobot`. The app uses `MockRobotLink` (telemetry + a
generated snapshot + accepts all control calls and logs them) instead of the native TUTK link, so you can
exercise the full loop, UI, and safety floor with no robot and no robot secrets. Useful for prompt
iteration and UI work.
