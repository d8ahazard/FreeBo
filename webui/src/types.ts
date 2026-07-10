export type Autonomy = "manual" | "assist" | "auto";

export type Mode = "observe" | "explore" | "command" | "conversational";

export type RobotVariant = "GENERIC" | "SE" | "AIR" | "AIR2" | "PRO";

export interface Settings {
  robot_link: "native" | "mock" | "native_x86" | "air2" | "air2_native";
  robot_variant: RobotVariant;
  ai_provider: string;
  ai_base_url: string;
  ai_api_key: string;
  ai_api_key_set: boolean;
  ai_model: string;
  ai_summarizer_model: string;
  ai_vision_model: string;
  setup_complete: boolean;
  talk_enabled: boolean;
  confirm_motion: boolean;
  allow_think: boolean;
  allow_motion: boolean;
  allow_video: boolean;
  allow_audio_in: boolean;
  asleep: boolean;
  overseer: boolean;
  supervisor: boolean;
  ai_supervisor_model: string;
  autonomy: Autonomy;
  mode: Mode;
  directive: string;
  max_speed: number;
  tick_seconds: number;
  goal: string;
  tts_engine: "piper" | "os" | "xtts";
  voice: string;
  // FX + personality preset names are server-driven (see TtsState.fx and the /api/state `personalities`
  // list) so new presets never require a UI change.
  voice_fx?: string;
  autodock_pct: number;
  resume_pct: number;
  robot_name: string;
  persona: string;
  personality?: string;
  owner_name: string;
  require_name: boolean;
  obey_owner_only: boolean;
  video_max_age_s?: number;
  telemetry_max_age_s?: number;
}

export interface TtsState {
  available: boolean;
  backend: string;
  voices?: string[];
  engine?: string;
  voice?: string;
  voice_missing?: boolean;
  fx?: string[];
}

// A one-click character bundle: voice + FX + personality preset + persona text (autobot/brain/personas.py).
export interface PersonaPack {
  id: string;
  label: string;
  blurb: string;
  voice: string;
  voice_fx: string;
  personality: string;
  persona: string;
  suggested_name: string;
  voice_installed: boolean;
  // "clone:<id>" when a real XTTS reference clip exists for this pack (the actual actor's voice);
  // "" = no clone yet, apply falls back to the Piper approximation.
  clone_voice: string;
}

export interface PendingApproval {
  id: string;
  tool: string;
  args: Record<string, unknown>;
  requester: string;
  reason: string;
  ts: number;
}

export interface Identity {
  owner: string;
  present: string[];
  recognizer: boolean;
  authority_active: boolean;
  pending: PendingApproval[];
}

export interface Provider {
  key: string;
  name: string;
  base_url: string;
  needs_key: boolean;
  fast: string;
  heavy: string;
  notes: string;
}

export interface Telemetry {
  connected?: boolean;
  paused?: boolean;
  awake?: boolean;
  battery?: number;
  charge?: number;
  codec?: string | null;
  frames_received?: number;
  toggles?: Record<string, boolean | null>;
  eyes_animation?: string | null;
  eye_animations?: string[];
  audio_out?: { sent: number; available: boolean | null } | null;
  resting?: boolean;
  sleeping?: boolean;
  video_frames?: number;
  touched?: boolean;
  imu?: Record<string, number> | number[];
  gyro?: Record<string, number> | number[];
  tof?: number;
  distance?: number;
  obstacle?: boolean;
  wifi?: number;
  wifiStrength?: number;
  laser?: number;
  moveSpeed?: number;
  moveMode?: number;
  lowBatteryPercentage?: number;
  avoidobstacle?: boolean;
}

export interface SlamMap {
  enabled: boolean;
  pose: { x: number; y: number; yaw_deg: number };
  trail: [number, number][];
  keyframes: number;
  frames: number;
}

export interface Capability {
  requested: boolean;
  effective: boolean;
  reason: string;
}
// keyed by think | motion | speak | listen | ai_vision (P0-R4.6)
export type Capabilities = Record<string, Capability>;

export interface BrainStatus {
  status: string;
  error: string | null;
  last_tick_ts: number;
  autonomy: Autonomy;
  running: boolean;
  behavior?: { scope: string; intent: string; detail?: string; voice_intent?: string | null; idle_s?: number };
  calibrated?: boolean;
  motion_state?: string | null;
  brain_mode?: string;
  vlm_ok?: boolean | null;
  // motion readiness (P0-R3.2/R3.3) + master inhibit + capability surface (P0-R4)
  estop_latched?: boolean;
  master_inhibited?: boolean;
  control_generation?: number;
  hold?: boolean;
  capabilities?: Capabilities;
  active_action?: { id: string; kind: string; state: string; result?: string | null } | null;
  video_age?: number | null;
  telemetry_age?: number | null;
  motion_block_reason?: string;
  motion_ready?: boolean;
}

export interface AudioStatus {
  enabled: boolean;
  stream_live: boolean;
  last_audio_age_ms: number | null;
  state: string;
  current_rms: number;
  noise_floor: number;
  enter_threshold: number;
  exit_threshold: number;
  vad_active: boolean;
  stt_active: boolean;
  stt_queue_depth: number;
  stt_queue_dropped?: number;
  listening_requested?: boolean;
  listening_effective?: boolean;
  transport_recovery?: string;
  speaking: boolean;
  bargein_ready: boolean;
  last_transcript: string;
  last_transcript_ts: number | null;
  error: string | null;
}

export interface BatteryThresholdState {
  status: "unknown" | "sending" | "synced" | "degraded" | "unsupported";
  configured: number | null;
  firmware: number | null;
  error?: string;
}

// Phase 1 observability: one row of the structured event journal — the exact shape of the server's
// Event.to_dict() (snake_case). Free-text fields are server-redacted; `detail` is a redacted object.
export interface EventRow {
  id: string;
  seq: number;
  process_session_id: string;
  ts_utc: string;
  ts_monotonic: number;
  category: string;
  type: string;
  source: string;
  requested?: string | null;
  effective?: string | null;
  reason?: string | null;
  outcome?: string | null;
  incident_id?: string | null;
  parent_event_id?: string | null;
  phase?: string | null;
  correlation_id?: string | null;
  command_id?: string | null;
  ticket_id?: number | null;
  process_instance_id?: string | null;
  sidecar_instance_id?: string | null;
  epoch?: number | null;
  generation?: number | null;
  latency_ms?: number | null;
  detail?: Record<string, unknown>;
}

export type AutobotEvent =
  | { type: "hello"; settings: Settings; brain: BrainStatus; tts: TtsState; identity?: Identity; audio?: AudioStatus; battery_threshold?: BatteryThresholdState }
  | { type: "settings"; changed: string[]; settings: Settings }
  | { type: "telemetry"; telemetry: Telemetry }
  | { type: "thought"; text: string; ts: number }
  | { type: "tool_call"; name: string; args: Record<string, unknown>; ts: number }
  | { type: "tool_result"; name: string; result: Record<string, unknown>; ts: number }
  | { type: "observation"; summary: string; telemetry: Telemetry; ts: number }
  | { type: "status"; status: string; error: string | null; ts: number }
  | { type: "speech"; text: string; b64: string; sr: number; ts: number }
  | { type: "error"; error: string; ts: number }
  | { type: "estop"; ok: boolean; latched?: boolean; master_inhibited?: boolean; generation?: number }
  | { type: "estop_reset"; ok: boolean; latched?: boolean; master_inhibited?: boolean }
  | { type: "capabilities"; master_inhibited: boolean; generation: number; capabilities: Capabilities; ts: number }
  | { type: "audio_status"; audio: AudioStatus; ts: number }
  | { type: "heard"; text: string; speaker: string; conversation_candidate?: boolean; ts: number }
  | { type: "approval_request"; id: string; tool: string; args: Record<string, unknown>; requester: string; reason: string; ts: number }
  | { type: "approval_resolved"; id: string; approved: boolean; ts: number }
  | { type: "proposal"; seq: number; verb: string; args: Record<string, unknown>; ts: number }
  | { type: "overseer_act"; kind: string; args: Record<string, unknown>; result: Record<string, unknown>; ts: number }
  | { type: "journal_event"; event: EventRow; cursor?: string };

export interface OverseerLogItem {
  id: number;
  // "proposal" = what the paralyzed brain tried to do; "act" = what the overseer actually sent to the robot.
  kind: "proposal" | "act";
  verb: string;
  args: Record<string, unknown>;
  result?: Record<string, unknown>;
  ts: number;
}

export interface FeedItem {
  id: number;
  kind: "thought" | "action" | "result" | "sees" | "error" | "estop" | "approval" | "heard";
  text: string;
  detail?: string;
  ts: number;
}
