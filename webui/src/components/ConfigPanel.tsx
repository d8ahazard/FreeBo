import { useEffect, useState } from "react";
import { api } from "../api";
import type { BatteryThresholdState, PersonaPack, Settings, TtsState } from "../types";

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="block">
      <span className="block text-[11px] text-mut mb-1">{label}</span>
      {children}
    </label>
  );
}

const input = "w-full bg-card2 border border-line rounded-lg px-3 py-2 text-sm";

// Display labels only — the preset LISTS come from the server (/api/state), so an unknown name still renders.
const PERSONALITY_LABELS: Record<string, string> = {
  friendly: "Friendly (default)",
  bubbly: "Bubbly — extra enthusiastic",
  aggro: "Aggro — grumpy, swears at walls",
  terminator: "Terminator — blunt, deadpan menace",
  butler: "Butler — dry British politeness",
  hal: "HAL — serene, quietly ominous",
  samantha: "Samantha — warm and curious",
  suave: "Suave — flamboyant Spanish charm",
};

const FX_LABELS: Record<string, string> = {
  none: "None",
  terminator: "Terminator — deep + metallic",
  chipmunk: "Chipmunk — high + fast",
  demon: "Demon — very deep + echo",
  hal: "HAL — slow, calm, faint reverb",
  jarvis: "Jarvis — crisp + polished",
};

export default function ConfigPanel({
  settings,
  tts,
  personas,
  personalities,
  batteryThreshold,
  onSave,
  onRefresh,
}: {
  settings: Settings;
  tts: TtsState | null;
  personas: PersonaPack[];
  personalities: string[];
  batteryThreshold: BatteryThresholdState | null;
  onSave: (changes: Partial<Settings>) => void;
  onRefresh: () => void | Promise<void>;
}) {
  // persona pack apply / voice download progress (packId or voice id -> busy), + last error surface
  const [busyPack, setBusyPack] = useState<string | null>(null);
  const [voiceErr, setVoiceErr] = useState<string | null>(null);
  const [customVoice, setCustomVoice] = useState("");

  const applyPack = async (p: PersonaPack) => {
    setBusyPack(p.id);
    setVoiceErr(null);
    try {
      if (p.clone_voice) {
        // A REAL cloned voice exists (XTTS ref of the actual actor) — use it. The Piper base stays the
        // automatic fallback when the eyes service is down, so grab it in the background if missing.
        if (!p.voice_installed) void api.downloadVoice(p.voice);
        onSave({ tts_engine: "xtts", voice: p.clone_voice, voice_fx: p.voice_fx, personality: p.personality, persona: p.persona });
      } else {
        if (!p.voice_installed) {
          const r = await api.downloadVoice(p.voice);
          if (!r.ok) {
            setVoiceErr(r.error || `voice download failed (HTTP ${r._status})`);
            return;
          }
        }
        onSave({ voice: p.voice, voice_fx: p.voice_fx, personality: p.personality, persona: p.persona, tts_engine: "piper" });
      }
      await onRefresh();
    } finally {
      setBusyPack(null);
    }
  };

  const downloadCustomVoice = async () => {
    const v = customVoice.trim();
    if (!v) return;
    setBusyPack("__custom__");
    setVoiceErr(null);
    try {
      const r = await api.downloadVoice(v);
      if (!r.ok) {
        setVoiceErr(r.error || `voice download failed (HTTP ${r._status})`);
        return;
      }
      setCustomVoice("");
      await onRefresh();
    } finally {
      setBusyPack(null);
    }
  };

  // XTTS voice cloning: name + a short reference clip -> selectable `clone:<name>` voice
  const [cloneName, setCloneName] = useState("");
  const [cloneFile, setCloneFile] = useState<File | null>(null);
  const uploadClone = async () => {
    if (!cloneName.trim() || !cloneFile) return;
    setBusyPack("__clone__");
    setVoiceErr(null);
    try {
      const r = await api.uploadCloneVoice(cloneName.trim(), cloneFile);
      if (!r.ok) {
        setVoiceErr(r.error || `clone upload failed (HTTP ${r._status})`);
        return;
      }
      onSave({ tts_engine: "xtts", voice: r.voice ?? `clone:${cloneName.trim()}` });
      setCloneName("");
      setCloneFile(null);
      await onRefresh();
    } finally {
      setBusyPack(null);
    }
  };

  // local draft for connection fields (saved on button); behavior saves immediately
  const [draft, setDraft] = useState({
    ai_base_url: settings.ai_base_url,
    ai_api_key: "",
    ai_model: settings.ai_model,
    ai_vision_model: settings.ai_vision_model ?? "",
  });

  useEffect(() => {
    setDraft((d) => ({
      ...d,
      ai_base_url: settings.ai_base_url,
      ai_model: settings.ai_model,
      ai_vision_model: settings.ai_vision_model ?? "",
    }));
  }, [settings.ai_base_url, settings.ai_model, settings.ai_vision_model]);

  const saveConn = () => {
    const changes: Partial<Settings> = {
      ai_base_url: draft.ai_base_url,
      ai_model: draft.ai_model,
      ai_vision_model: draft.ai_vision_model,
    };
    if (draft.ai_api_key) changes.ai_api_key = draft.ai_api_key;
    onSave(changes);
    setDraft((d) => ({ ...d, ai_api_key: "" }));
  };

  return (
    <div className="flex flex-col gap-5">
      {/* Behavior */}
      <section className="flex flex-col gap-3">
        <div className="text-[11px] uppercase tracking-wider text-mut">Behavior</div>
        <Field label="Autonomy">
          <div className="grid grid-cols-3 gap-2">
            {(["manual", "assist", "auto"] as const).map((m) => (
              <button
                key={m}
                onClick={() => onSave({ autonomy: m })}
                className={`rounded-lg py-2 text-sm border transition active:scale-95 ${
                  settings.autonomy === m ? "bg-accent border-accent" : "bg-card2 border-line"
                }`}
              >
                {m}
              </button>
            ))}
          </div>
        </Field>
        <Field label={`Max speed — ${settings.max_speed.toFixed(2)}`}>
          <input
            type="range"
            min={0}
            max={1}
            step={0.05}
            defaultValue={settings.max_speed}
            onChange={(e) => onSave({ max_speed: parseFloat(e.target.value) })}
            className="w-full accent-accent"
          />
        </Field>
        <Field label={`AI tick — ${settings.tick_seconds.toFixed(1)}s`}>
          <input
            type="range"
            min={1}
            max={15}
            step={0.5}
            defaultValue={settings.tick_seconds}
            onChange={(e) => onSave({ tick_seconds: parseFloat(e.target.value) })}
            className="w-full accent-accent"
          />
        </Field>
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={settings.talk_enabled}
            onChange={(e) => onSave({ talk_enabled: e.target.checked })}
          />
          Allow the robot to talk
          {tts && !tts.available && <span className="text-warn text-xs">(TTS unavailable: {tts.backend})</span>}
        </label>
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={settings.confirm_motion ?? true}
            onChange={(e) => onSave({ confirm_motion: e.target.checked })}
          />
          Confirm motion (detect stuck/blocked & escape)
        </label>
        <div className="grid grid-cols-2 gap-2">
          <Field label="Voice engine">
            <select className={input} value={settings.tts_engine} onChange={(e) => onSave({ tts_engine: e.target.value as Settings["tts_engine"] })}>
              <option value="piper">Piper (local neural)</option>
              <option value="xtts">XTTS (cloned voices, GPU eyes service)</option>
              <option value="os">OS voice</option>
            </select>
          </Field>
          <Field label="Voice">
            <select className={input} value={settings.voice} onChange={(e) => onSave({ voice: e.target.value })}>
              <option value="">{settings.tts_engine === "piper" ? "(first available / none)" : "(default)"}</option>
              {(tts?.voices ?? []).map((v) => <option key={v} value={v}>{v}</option>)}
            </select>
          </Field>
        </div>
        {tts?.voice_missing && (
          <div className="text-xs text-warn">
            Selected voice “{settings.voice}” isn’t downloaded — using a fallback voice. Download it below or pick another.
          </div>
        )}
        <Field label="Voice effect (applied to any engine/voice)">
          <select className={input} value={settings.voice_fx ?? "none"} onChange={(e) => onSave({ voice_fx: e.target.value })}>
            {(tts?.fx ?? ["none"]).map((fx) => (
              <option key={fx} value={fx}>{FX_LABELS[fx] ?? fx}</option>
            ))}
          </select>
        </Field>
        <Field label="Download a Piper voice by id (e.g. en_US-amy-medium — see rhasspy/piper-voices)">
          <div className="flex gap-2">
            <input className={input} placeholder="en_US-amy-medium" value={customVoice}
              onChange={(e) => setCustomVoice(e.target.value)}
              onKeyDown={(e) => { if (e.key === "Enter") void downloadCustomVoice(); }} />
            <button onClick={() => void downloadCustomVoice()} disabled={busyPack !== null}
              className="bg-card2 border border-line rounded-lg py-1.5 px-3 text-sm active:scale-95 whitespace-nowrap disabled:opacity-50">
              {busyPack === "__custom__" ? "Downloading…" : "Download"}
            </button>
          </div>
        </Field>
        <Field label="Clone any voice (XTTS): name + a 6–30s clean speech clip → selectable as clone:<name>">
          <div className="flex gap-2 items-center">
            <input className={input + " max-w-[130px]"} placeholder="arnold" value={cloneName}
              onChange={(e) => setCloneName(e.target.value)} />
            <input type="file" accept="audio/*" className="text-xs flex-1 min-w-0"
              onChange={(e) => setCloneFile(e.target.files?.[0] ?? null)} />
            <button onClick={() => void uploadClone()} disabled={busyPack !== null || !cloneName.trim() || !cloneFile}
              className="bg-card2 border border-line rounded-lg py-1.5 px-3 text-sm active:scale-95 whitespace-nowrap disabled:opacity-50">
              {busyPack === "__clone__" ? "Uploading…" : "Create clone"}
            </button>
          </div>
          <div className="text-[11px] text-mut mt-1">Runs on the GPU eyes service (needs coqui-tts installed there); falls back to Piper if it's down.</div>
        </Field>
        {voiceErr && <div className="text-xs text-warn">{voiceErr}</div>}
        <div className="flex items-center gap-2">
          <button
            onClick={async () => {
              try {
                const r = await fetch("/api/voice/say?text=__test__");
                if (!r.ok) return;
                const url = URL.createObjectURL(await r.blob());
                const a = new Audio(url);
                void a.play();
                a.onended = () => URL.revokeObjectURL(url);
              } catch { /* */ }
            }}
            className="bg-card2 border border-line rounded-lg py-1.5 px-3 text-sm active:scale-95"
          >
            🔊 Test voice (preview here)
          </button>
          <span className="text-xs text-mut">Plays in your browser. Robot speaker test is on the Control tab.</span>
        </div>
        {settings.tts_engine === "piper" && !(tts?.voices?.length) && (
          <div className="text-xs text-mut">No Piper voices yet — apply a Persona below (auto-downloads its voice), or download one by id above. See docs/VOICES.md.</div>
        )}
        {tts && <div className="text-xs text-mut">TTS backend: {tts.backend}</div>}
        <Field label={`Auto-dock at battery — ${settings.autodock_pct === 0 ? "off" : settings.autodock_pct + "%"}`}>
          <input type="range" min={0} max={60} step={5} defaultValue={settings.autodock_pct}
            onChange={(e) => onSave({ autodock_pct: parseInt(e.target.value, 10) })} className="w-full accent-accent" />
        </Field>
        <div className={`text-xs ${batteryThreshold?.status === "synced" ? "text-accent" : "text-gold"}`}>
          Firmware threshold: {batteryThreshold?.firmware == null ? "unknown" : `${batteryThreshold.firmware}%`}
          {" · "}{batteryThreshold?.status ?? "unknown"}
          {batteryThreshold?.error ? ` (${batteryThreshold.error})` : ""}
        </div>
        <Field label={`Resume roaming at battery — ${settings.resume_pct === 0 ? "stay docked" : settings.resume_pct + "%"}`}>
          <input type="range" min={0} max={100} step={5} defaultValue={settings.resume_pct}
            onChange={(e) => onSave({ resume_pct: parseInt(e.target.value, 10) })} className="w-full accent-accent" />
        </Field>
        <Field label="Goal for the AI">
          <textarea
            rows={3}
            defaultValue={settings.goal}
            onBlur={(e) => onSave({ goal: e.target.value })}
            className={input}
          />
        </Field>
      </section>

      {/* Personas — one-click character bundles (voice + FX + personality + persona text) */}
      {personas.length > 0 && (
        <section className="flex flex-col gap-3">
          <div className="text-[11px] uppercase tracking-wider text-mut">Personas</div>
          <div className="text-xs text-mut">
            One click sets the voice, voice effect, personality, and identity together. Everything stays
            individually adjustable below afterward.
          </div>
          <div className="grid grid-cols-1 gap-2">
            {personas.map((p) => {
              const packVoice = p.clone_voice || p.voice;
              const active = settings.voice === packVoice && (settings.voice_fx ?? "none") === p.voice_fx
                && settings.personality === p.personality;
              return (
                <div key={p.id} className={`rounded-lg border p-3 flex items-center gap-3 ${active ? "border-accent bg-card2" : "border-line bg-card2"}`}>
                  <div className="flex-1 min-w-0">
                    <div className="text-sm font-medium">
                      {p.label}
                      {active && <span className="text-accent text-xs ml-2">active</span>}
                    </div>
                    <div className="text-xs text-mut">{p.blurb}</div>
                    <div className="text-[11px] text-mut mt-0.5">
                      {p.clone_voice
                        ? <>voice: <span className="text-accent">real cloned voice</span> ({p.clone_voice})</>
                        : <>voice: {p.voice}{!p.voice_installed && " (will download, ~25 MB)"}</>}
                      {" · personality: "}{p.personality}
                      {p.suggested_name && ` · try naming it “${p.suggested_name}”`}
                    </div>
                  </div>
                  <button
                    onClick={() => void applyPack(p)}
                    disabled={busyPack !== null || active}
                    className="bg-accent border border-accent rounded-lg py-1.5 px-3 text-sm active:scale-95 disabled:opacity-50 whitespace-nowrap"
                  >
                    {busyPack === p.id ? "Applying…" : active ? "Applied" : "Apply"}
                  </button>
                </div>
              );
            })}
          </div>
        </section>
      )}

      {/* Persona & identity */}
      <section className="flex flex-col gap-3">
        <div className="text-[11px] uppercase tracking-wider text-mut">Persona &amp; identity</div>
        <div className="grid grid-cols-2 gap-2">
          <Field label="Name (it responds to this)">
            <input className={input} defaultValue={settings.robot_name} onBlur={(e) => onSave({ robot_name: e.target.value })} />
          </Field>
          <Field label="Owner / maker">
            <input className={input} defaultValue={settings.owner_name} onBlur={(e) => onSave({ owner_name: e.target.value })} />
          </Field>
        </div>
        <Field label="Personality (how it talks — switchable any time, also by voice: 'be aggro' / 'be jarvis' / 'be nice')">
          <select className={input} value={settings.personality ?? "friendly"} onChange={(e) => onSave({ personality: e.target.value })}>
            {(personalities.length ? personalities : ["friendly", "bubbly", "aggro"]).map((p) => (
              <option key={p} value={p}>{PERSONALITY_LABELS[p] ?? p}</option>
            ))}
          </select>
        </Field>
        <Field label="Persona (who it is — the base identity under the personality)">
          {/* key remounts the uncontrolled textarea when a persona pack rewrites the text */}
          <textarea key={settings.persona} rows={3} defaultValue={settings.persona} onBlur={(e) => onSave({ persona: e.target.value })} className={input} />
        </Field>
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" checked={settings.require_name} onChange={(e) => onSave({ require_name: e.target.checked })} />
          Only respond when addressed by name
        </label>
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" checked={settings.obey_owner_only} onChange={(e) => onSave({ obey_owner_only: e.target.checked })} />
          Obey owner only (others' commands need your approval)
        </label>
      </section>

      {/* Connections */}
      <section className="flex flex-col gap-3">
        <div className="text-[11px] uppercase tracking-wider text-mut">Connections</div>
        <div className="text-xs text-mut">
          Robot link:{" "}
          <span className="text-fg font-medium">{settings.robot_link}</span>
          {settings.robot_link === "mock" && " (hardware-free dev — no robot)"}
        </div>
        <Field label="AI base URL (OpenAI-compatible)">
          <input className={input} value={draft.ai_base_url} onChange={(e) => setDraft({ ...draft, ai_base_url: e.target.value })} />
        </Field>
        <Field label="AI API key">
          <input
            type="password"
            className={input}
            placeholder={settings.ai_api_key_set ? "(set — leave blank to keep)" : "sk-…"}
            value={draft.ai_api_key}
            onChange={(e) => setDraft({ ...draft, ai_api_key: e.target.value })}
          />
        </Field>
        <Field label={settings.ai_provider === "hybrid" ? "Cortex model (the thinking LLM)" : "AI model"}>
          <input className={input} value={draft.ai_model} onChange={(e) => setDraft({ ...draft, ai_model: e.target.value })} />
        </Field>
        <Field label="Vision model (hybrid caption brain — blank if the AI model can see)">
          <input className={input} placeholder="e.g. qwen2.5vl:7b (optional)" value={draft.ai_vision_model} onChange={(e) => setDraft({ ...draft, ai_vision_model: e.target.value })} />
        </Field>
        {settings.ai_provider === "hybrid" && (
          <div className="text-xs text-mut">
            Brain: <span className="text-fg">reflex + cortex</span> — the VLM service is the eyes, the model above is the cortex.
          </div>
        )}
        <button onClick={saveConn} className="bg-accent border border-accent rounded-lg py-2 text-sm font-medium active:scale-95">
          Save connections
        </button>
      </section>
    </div>
  );
}
