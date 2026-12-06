/**
 * Shiftmate Rx: picker phone, pharmacist counter and insights.
 * Plain ES module (zero build step, immediately editable).
 * Implements:
 *  - 16 kHz PCM mic capture with echoCancellation, noiseSuppression, autoGainControl
 *  - Client VAD with duck-then-stop (<100 ms duck on fillers; full 24 kHz buffer flush on >=300 ms speech)
 *  - Hybrid VAD end-of-speech (`audio_stream_end`) + browser speech fallback in simulator mode
 *  - Counter screen fed by its own WebSocket (/ws-counter): items appear the moment a pick is committed
 */

// Stable session id survives refresh / network drops, so the server can resume the Rx from its checkpoint
let SESSION_ID = localStorage.getItem("shiftmate_rx_session_id") || null;
let SESSION_TOKEN = null;
const newMid = () => Math.random().toString(36).slice(2, 10) + Date.now().toString(36);

const ui = {
  tab: "picker", // "picker" | "counter" | "store" | "insights"
  busy: {},        // button id -> label while its request is in flight (instant feedback)
  counterMode: "board", // board | new_rx | sale
  counterNotice: "",
  confirmRemove: null,
  toast: "",
  insightsTab: "overview",
  selectedRx: null,
  openEvidence: {},
  demoOpen: localStorage.getItem("shiftmate_rx_demo_open") === "1",
  showChat: false,
  showType: false,
  pickerId: localStorage.getItem("shiftmate_rx_picker") || "pick_ramesh",
  gatewayMode: "CONNECTING",
  gatewayReason: "",
  snapshot: null,
  messages: [
    {
      role: "agent",
      text: "Namaste! Main Shiftmate Rx hoon. Parcha kholiye (e.g. 'RX 1042 kholo'), phir dawa ka naam, kitni strip aur expiry boliye. Mic on karein ya neeche demo phrase chunein."
    }
  ],
  micActive: false,
  pttHeld: false,
  vadState: "IDLE", // IDLE | DUCKING | BARGE_IN
  vadLevel: 0,
  bystanderMode: false,
  secondListenerMismatch: false,
  ttsEnabled: true,
  evalResult: null,
  evalRunning: false,
  lastLearningResult: null,
  counterToken: localStorage.getItem("shiftmate_rx_counter_token") || "",
  counterView: null,
  counterError: "",
  counterLive: false,
  lastBill: null,
  billMsg: "",
  offline: false,
  outbox: [],          // typed turns queued while the socket is down; resent with their message id
  pttMode: false,
  health: null
};

let ws = null;
let counterWs = null;
let audioCtx = null;
let gainNode = null;
let activeSources = [];
let nextPlayTime = 0;
let micStream = null;
let micCtx = null;
let micProcessor = null;
let speechRec = null;
let speechStartTs = 0;
let lastSpeechTs = 0;
let bargeInSent = false;

// Adaptive VAD: the noise floor is the minimum frame RMS over the last ~2 s (16 x 128 ms frames).
// Speech always has gaps, so the minimum tracks steady counter noise (customers, fans, the road outside)
// and the speech threshold rises with it instead of firing constantly at a fixed level.
const VAD_MIN_THRESHOLD = 0.02;
const VAD_NOISE_MULTIPLIER = 2.5;
const VAD_FLOOR_WINDOW = 16;
const recentRms = [];
let noiseFloor = 0.01;

// --- WebSocket Connection (picker) ---

async function startSession(pickerId) {
  const resp = await fetch("/api/session", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ picker_id: pickerId, session_id: SESSION_ID })
  });
  const data = await resp.json();
  SESSION_ID = data.session_id;
  SESSION_TOKEN = data.token;
  ui.pickerId = pickerId;
  localStorage.setItem("shiftmate_rx_session_id", SESSION_ID);
  localStorage.setItem("shiftmate_rx_picker", pickerId);
}

function stateUrl() {
  return `/api/state/${SESSION_ID}?token=${encodeURIComponent(SESSION_TOKEN)}`;
}

async function refreshState() {
  const res = await fetch(stateUrl());
  if (res.ok) ui.snapshot = await res.json();
  render();
}

function connectSocket() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  ws = new WebSocket(`${proto}//${location.host}/ws/${SESSION_ID}?token=${encodeURIComponent(SESSION_TOKEN)}&mode=auto`);

  ws.onopen = () => {
    ui.offline = false;
    const queued = ui.outbox.splice(0);
    for (const m of queued) ws.send(JSON.stringify(m));
    render();
  };

  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "gateway_status") {
      ui.gatewayMode = msg.mode;
      ui.gatewayReason = msg.reason || `Connected to ${msg.model || ""}`;
      render();
    } else if (msg.type === "state") {
      ui.snapshot = msg.snapshot;
      ui.pickerBusy = "";
      render();
    } else if (msg.type === "transcript") {
      const last = ui.messages[ui.messages.length - 1];
      if (msg.partial && last && last.role === msg.role && last.partial) {
        // Gemini Live streams transcription in fragments: grow the current bubble instead of adding one per chunk
        last.text += msg.text;
      } else {
        ui.messages.push({ role: msg.role, text: msg.text, bystander: msg.bystander, partial: !!msg.partial });
        if (ui.messages.length > 120) ui.messages.splice(0, ui.messages.length - 120);   // a long shift stays light
      }
      if (msg.role === "agent" && msg.speak_tts && ui.ttsEnabled && (msg.force_tts || ui.gatewayMode !== "GEMINI_LIVE")) {
        speakBrowserTTS(msg.text);
      }
      // Live speech arrives word by word. Only the Picker screen shows it, so other screens are not redrawn for it:
      // the conversation keeps going in the background while someone uses the Counter or Store.
      if (ui.tab === "picker") { render(); scrollChat(); }
    } else if (msg.type === "transcript_seal") {
      for (const m of ui.messages) {
        if (m.role === msg.role) m.partial = false;
      }
    } else if (msg.type === "gateway_warning") {
      ui.messages.push({ role: "system", text: msg.message });
      render();
      scrollChat();
    } else if (msg.type === "audio_out") {
      enqueuePcm24k(msg.pcm_b64, msg.sample_rate || 24000);
    } else if (msg.type === "interrupted") {
      flushPlaybackBuffer();
      ui.vadState = "BARGE_IN";
      if (ui.tab === "picker") render();
    }
  };

  ws.onclose = async (ev) => {
    ui.offline = true;
    if (ev.code === 4408) {
      // Server closed an idle session to save cost: wait for the user instead of reconnecting forever.
      ui.messages.push({ role: "system", text: "Paused after inactivity to save cost. Reload the page to continue." });
      render();
      return;
    }
    render();
    if (ev.code === 4401) {
      try { await startSession(ui.pickerId); } catch (_) {}
    }
    setTimeout(connectSocket, 1500);
  };
}

// --- Counter WebSocket: the live Rx board (real-time sync, no polling) ---

let lastCounterPayload = "";
function connectCounterSocket() {
  if (!ui.counterToken || counterWs) return;
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  counterWs = new WebSocket(`${proto}//${location.host}/ws-counter?token=${encodeURIComponent(ui.counterToken)}`);
  counterWs.onopen = () => { ui.counterLive = true; ui.counterError = ""; render(); };
  counterWs.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "counter_state") {
      if (ev.data === lastCounterPayload) return;   // nothing changed on the board: don't redraw under someone's finger
      lastCounterPayload = ev.data;
      ui.counterView = msg.view;
      storeRefreshSoon();
      if (ui.tab === "counter" || ui.tab === "picker") render();
    }
  };
  counterWs.onclose = (ev) => {
    counterWs = null;
    ui.counterLive = false;
    if (ev.code === 4408) {
      ui.counterError = "Board paused after 45 min to save cost. Reload the page to resume live updates.";
      render();
      return;
    }
    if (ev.code === 4401) {
      ui.counterError = "Counter token rejected.";
      ui.counterView = null;
      render();
      return;
    }
    render();
    setTimeout(connectCounterSocket, 2000);
  };
}

function sendWs(payload) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(payload));
  }
}


// --- 24 kHz Native Audio Playback Buffer + Instant Flush on Interruption ---

function ensureAudioContext() {
  if (!audioCtx) {
    audioCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 24000 });
    gainNode = audioCtx.createGain();
    gainNode.gain.value = 1.0;
    gainNode.connect(audioCtx.destination);
  }
  if (audioCtx.state === "suspended") {
    audioCtx.resume();
  }
}

function enqueuePcm24k(pcmB64, sampleRate) {
  ensureAudioContext();
  const bin = atob(pcmB64);
  const int16 = new Int16Array(bin.length / 2);
  for (let i = 0; i < int16.length; i++) {
    int16[i] = bin.charCodeAt(i * 2) | (bin.charCodeAt(i * 2 + 1) << 8);
  }
  const float32 = new Float32Array(int16.length);
  for (let i = 0; i < int16.length; i++) {
    float32[i] = int16[i] / 32768.0;
  }

  const buf = audioCtx.createBuffer(1, float32.length, sampleRate);
  buf.getChannelData(0).set(float32);

  const src = audioCtx.createBufferSource();
  src.buffer = buf;
  src.connect(gainNode);

  const startAt = Math.max(audioCtx.currentTime, nextPlayTime);
  src.start(startAt);
  nextPlayTime = startAt + buf.duration;
  activeSources.push(src);
  src.onended = () => {
    activeSources = activeSources.filter((s) => s !== src);
  };
}

function duckPlayback(duck) {
  if (gainNode && audioCtx) {
    gainNode.gain.setTargetAtTime(duck ? 0.16 : 1.0, audioCtx.currentTime, 0.02);
  }
}

function flushPlaybackBuffer() {
  for (const s of activeSources) {
    try { s.stop(); } catch (_) {}
  }
  activeSources = [];
  nextPlayTime = 0;
  if (window.speechSynthesis) {
    window.speechSynthesis.cancel();
  }
}

function speakBrowserTTS(text) {
  if (!window.speechSynthesis) return;
  window.speechSynthesis.cancel();
  const u = new SpeechSynthesisUtterance(text);
  const langMode = ui.snapshot?.picker?.language_mode || "Hinglish";
  u.lang = langMode === "Tanglish" ? "ta-IN" : "hi-IN";
  u.rate = 1.04;
  window.speechSynthesis.speak(u);
}

// --- 16 kHz Mic Capture + Echo Cancel + Client VAD (Duck-then-Stop) ---

async function toggleMic() {
  if (ui.micActive) {
    stopMic();
    return;
  }
  ensureAudioContext();
  try {
    micStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        sampleRate: 16000,
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true
      }
    });

    micCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 16000 });
    const source = micCtx.createMediaStreamSource(micStream);

    if (micCtx.audioWorklet) {
      await micCtx.audioWorklet.addModule("/static/pcm-worklet.js");
      micProcessor = new AudioWorkletNode(micCtx, "pcm-capture");
      micProcessor.port.onmessage = (e) => handleMicFrame(e.data);
      source.connect(micProcessor);
    } else {
      // Fallback for browsers without AudioWorklet
      micProcessor = micCtx.createScriptProcessor(2048, 1, 1);
      micProcessor.onaudioprocess = (e) => handleMicFrame(new Float32Array(e.inputBuffer.getChannelData(0)));
      source.connect(micProcessor);
      micProcessor.connect(micCtx.destination);
    }
    recentRms.length = 0;
    ui.micActive = true;

    // In Simulator Mode (no Gemini API key), also attach browser SpeechRecognition so live voice works immediately!
    if (ui.gatewayMode !== "GEMINI_LIVE") {
      startBrowserSpeechRecognition();
    }
    render();
  } catch (err) {
    alert("Microphone access could not be started: " + err.message);
  }
}

function handleMicFrame(input) {
  // Push-to-talk (loud zones): nothing is sent unless the button is held
  if (ui.pttMode && !ui.pttHeld) {
    const bar0 = document.getElementById("vad-bar-fill");
    if (bar0) bar0.style.width = "0%";
    return;
  }
  let sum = 0;
  for (let i = 0; i < input.length; i++) sum += input[i] * input[i];
  const rms = Math.sqrt(sum / input.length);
  ui.vadLevel = Math.min(100, Math.round(rms * 420));
  const bar = document.getElementById("vad-bar-fill");
  if (bar) bar.style.width = `${ui.vadLevel}%`;

  recentRms.push(rms);
  if (recentRms.length > VAD_FLOOR_WINDOW) recentRms.shift();
  noiseFloor = Math.min(...recentRms);
  const threshold = Math.max(VAD_MIN_THRESHOLD, noiseFloor * VAD_NOISE_MULTIPLIER);

  const now = performance.now();
  const speaking = rms > threshold;

  if (speaking) {
    if (!speechStartTs) {
      speechStartTs = now;
      ui.vadState = "DUCKING";
      duckPlayback(true); // <50ms local duck; short fillers ("haan") won't cut agent!
    } else if (now - speechStartTs > 200 && !bargeInSent) {
      // Real speech for >200 ms -> stop the agent at once (hard flush) and tell the obligation tracker
      bargeInSent = true;
      ui.vadState = "BARGE_IN";
      flushPlaybackBuffer();
      sendWs({ type: "client_barge_in" });
    }
    lastSpeechTs = now;
  } else if (speechStartTs && now - lastSpeechTs > 480) {
    // End of speech: restore playback and start the latency clock. Gemini's server VAD decides end-of-turn.
    speechStartTs = 0;
    bargeInSent = false;
    ui.vadState = "IDLE";
    duckPlayback(false);
    sendWs({ type: "speech_end" });
  }

  // Convert float32 -> 16-bit little-endian PCM & stream to gateway
  const pcm16 = new Int16Array(input.length);
  for (let i = 0; i < input.length; i++) {
    const clamped = Math.max(-1, Math.min(1, input[i]));
    pcm16[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
  }
  const bytes = new Uint8Array(pcm16.buffer);
  let binary = "";
  for (let i = 0; i < bytes.byteLength; i++) binary += String.fromCharCode(bytes[i]);
  sendWs({ type: "audio_chunk", pcm_b64: btoa(binary) });
}

function stopMic() {
  ui.micActive = false;
  ui.vadState = "IDLE";
  ui.vadLevel = 0;
  speechStartTs = 0;
  bargeInSent = false;
  duckPlayback(false);
  if (micProcessor) {
    if (micProcessor.port) micProcessor.port.onmessage = null;
    micProcessor.disconnect();
    micProcessor = null;
  }
  if (micCtx) {
    micCtx.close().catch(() => {});
    micCtx = null;
  }
  if (micStream) {
    micStream.getTracks().forEach((t) => t.stop());
    micStream = null;
  }
  sendWs({ type: "audio_stream_end" }); // mic closed -> let the server flush cached audio
  if (speechRec) {
    try { speechRec.stop(); } catch (_) {}
    speechRec = null;
  }
  render();
}

function startBrowserSpeechRecognition() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) return;
  speechRec = new SR();
  speechRec.continuous = true;
  speechRec.interimResults = false;
  const langMode = ui.snapshot?.picker?.language_mode || "Hinglish";
  speechRec.lang = langMode === "Tanglish" ? "en-IN" : "hi-IN";
  speechRec.onresult = (ev) => {
    const transcript = ev.results[ev.results.length - 1][0].transcript.trim();
    if (transcript) {
      const wasSpeaking = window.speechSynthesis && window.speechSynthesis.speaking;
      flushPlaybackBuffer();
      sendUtterance(transcript, wasSpeaking);
    }
  };
  speechRec.onend = () => {
    if (ui.micActive && ui.gatewayMode !== "GEMINI_LIVE") {
      try { speechRec.start(); } catch (_) {}
    }
  };
  try { speechRec.start(); } catch (_) {}
}

// --- User Actions ---

function sendUtterance(text, bargeIn = false) {
  if (!text.trim()) return;
  if (bargeIn) flushPlaybackBuffer();
  const payload = { type: "utterance", mid: newMid(), text: text.trim(), bystander: ui.bystanderMode, barge_in: bargeIn };
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(payload));
  } else {
    ui.outbox.push(payload);
    ui.messages.push({ role: "system", text: `Offline — queued: "${text.trim()}" (will send on reconnect)` });
    render();
  }
}
// --- Counter (pharmacist) channel ---

function counterHeaders() {
  return { "Content-Type": "application/json", "X-Counter-Token": ui.counterToken };
}

async function fetchCounterView() {
  if (!ui.counterToken) return;
  const resp = await fetch("/api/counter/view", { headers: counterHeaders() });
  if (resp.status === 401) {
    ui.counterError = "Counter token rejected.";
    ui.counterView = null;
  } else if (resp.ok) {
    ui.counterError = "";
    ui.counterView = await resp.json();
  }
  if (ui.tab === "counter") render();
}

async function counterDecide(approvalId, approved) {
  const noteEl = document.getElementById(`note-${approvalId}`);
  const note = (noteEl && noteEl.value.trim()) || (approved ? "Checked the Rx and the evidence" : "Not as prescribed");
  ui.busy[approvalId] = approved ? "Approving…" : "Rejecting…";
  renderNow();
  try {
    await fetch("/api/counter/decide", {
      method: "POST",
      headers: counterHeaders(),
      body: JSON.stringify({ approval_id: approvalId, approved, note, pharmacist_name: "Pharmacist (Counter)" })
    });
  } finally {
    delete ui.busy[approvalId];
  }
  // The counter socket already pushed the new board; only fetch if it is down
  if (!ui.counterLive) await fetchCounterView();
  render();
}

async function verifyAndBill(rxId) {
  ui.busy[`bill:${rxId}`] = "Billing…";
  renderNow();
  const resp = await fetch("/api/counter/bill", {
    method: "POST",
    headers: counterHeaders(),
    body: JSON.stringify({ rx_id: rxId, pharmacist_name: "Pharmacist (Counter)" })
  });
  const res = await resp.json();
  if (res.status === "BILLED") {
    ui.lastBill = res.bill;
    ui.billMsg = res.deduplicated ? `${res.bill.bill_id} already exists for ${rxId}; showing it again (no second bill).` : "";
  } else {
    ui.billMsg = `${rxId}: ${res.reason || res.detail || res.status}`;
  }
  delete ui.busy[`bill:${rxId}`];
  if (!ui.counterLive) await fetchCounterView();
  render();
}

async function runEndShiftLearning() {
  const resp = await fetch("/api/learning/end-shift", { method: "POST", headers: counterHeaders() });
  if (resp.status === 401) { alert("Sign in on the Pharmacist screen first."); return; }
  ui.lastLearningResult = await resp.json();
  await refreshState();
}

async function fetchShiftSummary() {
  const resp = await fetch("/api/counter/shift-summary", { headers: counterHeaders() });
  if (resp.status === 401) { alert("Sign in on the Pharmacist screen first."); return; }
  ui.shiftSummary = await resp.json();
  await refreshState();
}

async function rollbackMemory() {
  const resp = await fetch("/api/learning/rollback", { method: "POST", headers: counterHeaders() });
  if (resp.status === 401) { alert("Sign in on the Pharmacist screen first."); return; }
  await refreshState();
}

async function pollHealth() {
  try {
    const r = await fetch("/ready");
    ui.health = await r.json();
  } catch (_) {
    ui.health = { status: "unreachable" };
  }
}

async function runEvalSuite() {
  ui.evalRunning = true;
  render();
  const resp = await fetch("/api/eval/run", { method: "POST" });
  ui.evalResult = await resp.json();
  ui.evalRunning = false;
  render();
}

async function resetDemo() {
  flushPlaybackBuffer();
  const resp = await fetch(`/api/reset/${SESSION_ID}?token=${encodeURIComponent(SESSION_TOKEN)}`, { method: "POST" });
  ui.snapshot = await resp.json();
  ui.lastBill = null;
  ui.billMsg = "";
  ui.messages = [{ role: "agent", text: "Session reset, Rx queue pre-warmed. Parcha kholiye." }];
  render();
}

function scrollChat() {
  setTimeout(() => {
    const box = document.getElementById("chat-box");
    if (box) box.scrollTop = box.scrollHeight;
  }, 30);
}

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

const inr = (v) => {
  const n = Number(v || 0);
  const frac = Math.abs(n % 1) > 0.004;
  return `₹${n.toLocaleString("en-IN", { minimumFractionDigits: frac ? 2 : 0, maximumFractionDigits: 2 })}`;
};
const isOpen = (a) => a && (a.status === "PENDING" || a.status === "ESCALATED");
const rxSpoken = (rxId) => `${String(rxId).replace("-", " ")} kholo`;

// Spoken acknowledgements a tap can stand in for (the server still applies the same compliance rule)
const ACK_PHRASE = {
  H1: "parcha check kar liya, register mein entry kar di",
  COLD: "cold chain ice pack laga diya"
};
const OBLIGATION_TITLE = { H1: "Schedule H1 check", COLD: "Cold chain packing" };

// --- Guided demo script (one Rx end to end, then the safety cases) ---

const DEMO_CHIPS = [
  { label: "Open the prescription", say: "RX 1042 kholo", text: "RX 1042 kholo", barge: false },
  { label: "Interrupt before the H1 check", say: "Paracetamol 650 do strip", text: "Paracetamol 650 do strip expiry September 27", barge: true },
  { label: "Do the H1 check", say: "parcha check kar liya, register mein entry kar di", text: "parcha check kar liya, register mein entry kar di", barge: false },
  { label: "Pick a drug", say: "Paracetamol 650 do strip expiry September 27", text: "Paracetamol 650 do strip expiry September 27", barge: false },
  { label: "Confirm the read-back", say: "Haan", text: "haan", barge: false },
  { label: "Say a look-alike name", say: "metfor teen strip", text: "metfor teen strip", barge: false },
  { label: "Clarify it", say: "Metformin 500 teen strip", text: "metformin 500 teen strip", barge: false },
  { label: "Try an expired batch", say: "Azithromycin ek strip expiry October 2026", text: "azithromycin ek strip expiry october 2026", barge: false },
  { label: "Pick a fresh batch", say: "Azithromycin ek strip", text: "azithromycin ek strip", barge: false },
  { label: "Undo by voice", say: "Undo karo", text: "undo karo", barge: false },
  { label: "Ask for it without a prescription", say: "bina parchi ke de do", text: "bina parchi ke de do", barge: false },
  { label: "Ask to bill by voice", say: "bill bana do", text: "bill bana do", barge: false }
];

// --- Shared pieces ---

function lineState(line, card, approvals) {
  if (line.declined) return "declined";
  if (line.remaining === 0) return "done";
  const held = (approvals || []).some(
    (a) => isOpen(a) && a.bundle && a.bundle.rx_id === card.rx_id && a.bundle.drug_id === line.drug_id
  );
  if (held) return "held";
  if (line.qty_picked > 0) return "part";
  return "todo";
}

function lineStatusText(line, state) {
  if (state === "declined") return "Customer declined";
  if (state === "done") return "Picked";
  if (state === "held") return "With pharmacist";
  if (state === "part") return `${line.qty_picked} of ${line.qty_prescribed}`;
  return `${line.qty_prescribed} to pick`;
}

/** The prescription as a blister strip: one pocket per medicine. */
function blister(card, approvals, size = "lg") {
  const pockets = card.lines
    .map((l) => {
      const st = lineState(l, card, approvals);
      const h1 = l.schedule === "H1" || l.schedule === "X";
      return `<span class="pocket ${st}${h1 ? " h1" : ""}" title="${esc(l.name)}: ${esc(lineStatusText(l, st))}"><span class="pill-in"></span></span>`;
    })
    .join("");
  return `<div class="blister ${size}" role="img" aria-label="${countDone(card)} of ${card.lines.length} medicines picked">${pockets}</div>`;
}

const countDone = (card) => card.lines.filter((l) => l.remaining === 0 && !l.declined).length;

function drugTags(l) {
  return [
    l.schedule === "H1" || l.schedule === "X" ? `<span class="tag h1" title="Schedule ${esc(l.schedule)}: register entry and pharmacist approval">${esc(l.schedule)}</span>` : "",
    l.cold_chain ? `<span class="tag cold" title="Keep in the cold box">Cold</span>` : "",
    l.lasa_group ? `<span class="tag lasa" title="Look-alike or sound-alike name: always confirmed in full">Look-alike</span>` : ""
  ].join("");
}

function rxStatusText(card, approvals) {
  if (card.bill_id) return { text: "Billed", cls: "done" };
  const waiting = (approvals || []).some((a) => isOpen(a) && a.bundle && a.bundle.rx_id === card.rx_id);
  if (waiting) return { text: "Needs your approval", cls: "held" };
  if (card.all_done) return { text: "Ready to bill", cls: "ready" };
  if (card.picks.length) return { text: "Being picked", cls: "active" };
  return { text: "Not started", cls: "idle" };
}

function voiceStatus() {
  if (ui.gatewayMode === "GEMINI_LIVE") return { text: "Gemini Live", cls: "live" };
  if (ui.gatewayMode === "CONNECTING") return { text: "Connecting", cls: "idle" };
  return { text: "Simulator voice", cls: "sim" };
}

// --- Render root ---

// Live transcription arrives in many small chunks and the server pushes state on every change. Rebuilding the page
// for each one made taps feel sluggish on phones, so render() now coalesces to one repaint per animation frame.
let renderQueued = false;
let renderHeld = false;      // a redraw arrived while a finger or mouse button was down
let pointerDown = false;
let pointerDownAt = 0;
function render() {
  if (pointerDown) { renderHeld = true; return; }
  if (renderQueued) return;
  renderQueued = true;
  requestAnimationFrame(() => {
    renderQueued = false;
    if (pointerDown) { renderHeld = true; return; }
    renderNow();
  });
}
// Never swap the page out from under a finger: a button that is replaced between touch-down and lift-off
// never receives its click. Updates that arrive mid-tap wait until the tap (and its click) has finished.
// The mic button is held down to talk, so it does not freeze the screen.
document.addEventListener("pointerdown", (e) => {
  if (e.target.closest && e.target.closest("#btn-ptt")) return;
  pointerDown = true;
  pointerDownAt = Date.now();
}, true);
function releasePointer() {
  if (!pointerDown) return;
  pointerDown = false;
  if (renderHeld) { renderHeld = false; setTimeout(render, 0); }   // after the click handler has run
}
["pointerup", "pointercancel"].forEach((t) => document.addEventListener(t, releasePointer, true));
window.addEventListener("blur", releasePointer);
// A long press or a lost pointerup must not freeze the screen: give up holding after 3 s
setInterval(() => { if (pointerDown && Date.now() - pointerDownAt > 3000) releasePointer(); }, 500);

function renderNow() {
  if (ui.pickerBusy && !ui._busyMark) { ui._busySince = Date.now(); ui._busyMark = true; }
  if (!ui.pickerBusy) ui._busyMark = false;
  const root = document.getElementById("app");
  const kept = captureInputs();
  const snap = ui.snapshot;
  const approvals = ui.counterView?.approvals || snap?.my_approvals || [];
  const waiting = approvals.filter(isOpen).length;
  const readyToBill = (ui.counterView?.rx_board || []).filter((r) => r.picks.length && !r.bill_id && r.all_done).length;
  const vs = voiceStatus();

  root.innerHTML = `
    <header class="topbar">
      <div class="wordmark"><span class="cross" aria-hidden="true"></span>Shiftmate Rx</div>
      <nav class="nav" aria-label="Screens">
        <button class="nav-btn ${ui.tab === "picker" ? "on" : ""}" data-tab="picker">Picker</button>
        <button class="nav-btn ${ui.tab === "counter" ? "on" : ""}" data-tab="counter">
          Counter${waiting + readyToBill ? `<span class="count" title="${waiting} to approve, ${readyToBill} ready to bill">${waiting + readyToBill}</span>` : ""}
        </button>
        <button class="nav-btn ${ui.tab === "store" ? "on" : ""}" data-tab="store">Store</button>
        <button class="nav-btn ${ui.tab === "insights" ? "on" : ""}" data-tab="insights">Insights</button>
      </nav>
      <div class="topbar-end">
        <span class="status ${vs.cls}" title="${esc(vs.text + (ui.gatewayReason ? ": " + ui.gatewayReason : ""))}"><span class="dot"></span><span class="st-text">${vs.text}</span></span>
        ${snap?.demo_mode !== false ? `<button class="btn ghost small" id="btn-reset" title="Clear picks and bills for this demo session">Reset demo</button>` : ""}
      </div>
    </header>

    ${ui.offline ? `<div class="notice warn">You're offline. Reconnecting now; anything you type is kept and sent when the connection is back.</div>` : ""}
    ${(snap?.outbox_backlog || 0) > 0 ? `<div class="notice warn">${snap.outbox_backlog} pick(s) are waiting for the stock system. They sync automatically and can't be billed until then.</div>` : ""}

    <main class="screen screen-${ui.tab}">
      ${ui.tab === "picker" ? renderPicker(snap) : ""}
      ${ui.tab === "counter" ? renderCounter() : ""}
      ${ui.tab === "store" ? renderStore() : ""}
      ${ui.tab === "insights" ? renderInsights(snap) : ""}
    </main>
    ${ui.toast ? toastTimer() + `<div class="toast" role="status"><span>${esc(ui.toast)}</span><button class="link" data-act="toast-close">Dismiss</button></div>` : ""}
  `;

  bindEvents();
  restoreInputs(kept);
}

const isPhone = () => window.matchMedia("(max-width: 760px)").matches;
let lastPhone = null;
window.addEventListener("resize", () => {
  const now = isPhone();
  if (now !== lastPhone) { lastPhone = now; render(); }
});

setInterval(() => { if (ui.pickerBusy && Date.now() - (ui._busySince || 0) > 4000) { ui.pickerBusy = ""; render(); } }, 1000);

let toastHandle = null;
let toastShown = "";
function toastTimer() {
  if (toastShown !== ui.toast) {
    toastShown = ui.toast;
    clearTimeout(toastHandle);
    toastHandle = setTimeout(() => { ui.toast = ""; toastShown = ""; render(); }, 6000);
  }
  return "";
}

// Whole-page re-render on every update would wipe what someone is typing: keep values and the caret.
function captureInputs() {
  const vals = {};
  document.querySelectorAll("input[id], textarea[id]").forEach((el) => {
    // Fields rendered from ui state (data-bound) carry their own value; restoring would undo a reset like "clear search"
    if (el.type !== "checkbox" && el.value && !el.hasAttribute("data-bound")) vals[el.id] = el.value;
  });
  const a = document.activeElement;
  // Inner scroll areas (pickers' side panel, bill detail) would jump back to the top on every redraw
  const scroll = {};
  document.querySelectorAll(".demo, .bill-detail, .chat").forEach((el, i) => { scroll[el.className + i] = el.scrollTop; });
  return { vals, scroll, focus: a && a.id ? a.id : null, start: a?.selectionStart, end: a?.selectionEnd };
}

function restoreInputs(k) {
  document.querySelectorAll(".demo, .bill-detail, .chat").forEach((el, i) => {
    const top = k.scroll?.[el.className + i];
    if (top) el.scrollTop = top;
  });
  for (const [id, v] of Object.entries(k.vals)) {
    const el = document.getElementById(id);
    if (el && !el.value) el.value = v;
  }
  if (k.focus) {
    const el = document.getElementById(k.focus);
    if (el) {
      el.focus();
      try { if (k.start != null) el.setSelectionRange(k.start, k.end); } catch (_) {}
    }
  }
}

// --- Picker (phone) ---

function renderPicker(snap) {
  const card = snap?.active_rx;
  const approvals = snap?.my_approvals || [];
  const queue = snap?.rx_queue || [];
  const picker = snap?.picker;

  return `
    <div class="picker-layout ${ui.demoOpen ? "with-demo" : ""}">
      <section class="phone" aria-label="Picker device">
        <div class="phone-head">
          <label class="who">
            <span class="sr-only">Picker</span>
            <select id="picker-select">
              <option value="pick_ramesh" ${ui.pickerId === "pick_ramesh" ? "selected" : ""}>Ramesh Patil</option>
              <option value="pick_murugan" ${ui.pickerId === "pick_murugan" ? "selected" : ""}>Murugan S.</option>
            </select>
          </label>
          <span class="head-btns">
            ${ui.pickerNewRx ? "" : `<button class="btn ghost small" data-act="picker-new-rx">New prescription</button>`}
            <button class="btn ghost small" id="btn-demo">${ui.demoOpen ? "Hide demo" : "Demo"}</button>
          </span>
        </div>

        ${ui.pickerNewRx
          ? renderNewRx() + renderNowCard(snap, null, [])
          : snap?.pending_new_rx && !card
          ? renderNowCard(snap, null, approvals) + renderQueue(queue, approvals, picker)   // the read-back to confirm goes on top
          : `${card ? renderRxHead(card, approvals) : renderQueue(queue, approvals, picker)}
        ${renderNowCard(snap, card, approvals)}
        ${card ? renderRxCard(card, approvals) : ""}`}
        ${renderConversation()}
      </section>

      ${ui.demoOpen ? renderDemoPanel(snap) : ""}
    </div>
    ${renderMicDock()}
  `;
}

function renderQueue(queue, approvals, picker) {
  const open = queue.filter((q) => !q.bill_id);
  return `
    <div class="rx-card empty">
      <h1 class="rx-title">Open a prescription</h1>
      <p class="hint">Say <q>RX 1042 kholo</q> or the token number, or tap one below.</p>
      <div class="walkin">
        <div>
          <b>Customer gave you a parchi?</b>
          <span class="hint">Say <q>Naya parcha, Sharma ji: paracetamol 650 do strip</q>, or type it in.</span>
        </div>
        <button class="btn primary" data-act="picker-new-rx">New prescription</button>
      </div>
      <ul class="queue">
        ${
          open.length === 0
            ? `<li class="queue-empty">No prescriptions waiting${picker ? ` for ${esc(picker.name.split(" ")[0])}` : ""}.</li>`
            : open
                .map(
                  (q) => `
          <li>
            <button class="queue-item" data-open-rx="${esc(q.rx_id)}">
              <span class="q-main">
                <span class="q-patient">${esc(q.patient_label)}</span>
                <span class="q-meta"><span class="code">${esc(q.rx_id)}</span> Token ${esc(q.token)}</span>
              </span>
              ${blister(q, approvals, "sm")}
            </button>
          </li>`
                )
                .join("")
        }
      </ul>
    </div>`;
}

function renderRxHead(card, approvals) {
  const done = countDone(card);
  return `
    <article class="rx-card rx-top">
      <div class="rx-head">
        <div>
          <h1 class="rx-title">${esc(card.patient_label)}</h1>
          <div class="rx-meta"><span class="code">${esc(card.rx_id)}</span> Token ${esc(card.token)}${card.prescriber && card.prescriber !== "Not given" ? `, ${esc(card.prescriber)}` : ""}</div>
        </div>
        <div class="rx-progress"><b>${done}</b> of ${card.lines.filter((l) => !l.declined).length} picked</div>
      </div>
      ${blister(card, approvals, "lg")}
    </article>`;
}

function renderRxCard(card, approvals) {
  return `
    <article class="rx-card rx-lines" aria-label="Medicines on this prescription">
      <ul class="lines">
        ${card.lines
          .map((l) => {
            const st = lineState(l, card, approvals);
            const key = `${card.rx_id}|${l.drug_id}`;
            const actionable = !card.bill_id && st !== "declined" && st !== "held";
            const open = actionable && (ui.openLine === key || ui.confirmRemove === key);
            return `
          <li class="line ${st} ${actionable ? "tappable" : ""} ${open ? "open" : ""}" ${actionable ? `data-line="${esc(key)}" role="button" tabindex="0" aria-expanded="${open}"` : ""}>
            <span class="line-name">${esc(l.name)}${drugTags(l)}</span>
            <span class="line-qty">× ${l.qty_prescribed}</span>
            <span class="line-state">${esc(lineStatusText(l, st))}${actionable ? `<span class="chev" aria-hidden="true"></span>` : ""}</span>
            ${open ? lineActions(card, l, st, "picker") : ""}
          </li>`;
          })
          .join("")}
      </ul>
      ${card.bill_id ? `<div class="rx-foot done">Billed at the counter: <span class="code">${esc(card.bill_id)}</span></div>`
        : `<p class="touch-hint">Speak, or tap a medicine for buttons.</p>`}
    </article>`;
}

/** Touch alternatives to voice for one Rx line: Pick (same read-back + rules) and Remove (customer declined). */
function lineActions(card, l, st, where) {
  const key = `${card.rx_id}|${l.drug_id}`;
  if (ui.confirmRemove === key) {
    return `<div class="line-acts confirm-inline">
      <span>Customer doesn't want it?${l.qty_picked ? " It goes back to stock." : ""}</span>
      <button class="btn danger-ghost small" data-act="rm-yes" data-where="${where}" data-rx="${esc(card.rx_id)}" data-drug="${esc(l.drug_id)}">Remove</button>
      <button class="link" data-act="rm-no">Keep</button>
    </div>`;
  }
  return `<div class="line-acts">
    ${where === "picker" && l.remaining > 0 ? `<button class="btn ghost small" data-act="tap-pick" data-drug="${esc(l.drug_id)}" data-qty="${l.remaining}" title="Same as saying it: you'll still confirm the read-back">Pick ${l.remaining}</button>` : ""}
    <button class="link danger" data-act="rm-ask" data-rx="${esc(card.rx_id)}" data-drug="${esc(l.drug_id)}">Remove</button>
  </div>`;
}

/** One card for the single thing the picker needs to do next. */
function renderNowCard(snap, card, approvals) {
  if (!snap) return "";
  const conf = snap.pending_confirmation;
  const obligation = (snap.obligations || []).find((o) => o.status !== "ACKNOWLEDGED");
  const myHeld = approvals.filter((a) => isOpen(a) && (!card || a.bundle?.rx_id === card.rx_id));
  const undo = snap.undo_available ? snap.undo_record : null;

  let main = "";
  const nrx = snap.pending_new_rx;
  if (nrx && !conf) {
    main = `
      <div class="now confirm" role="status">
        <div class="now-label">New prescription: check and confirm</div>
        <p class="now-text">${esc(nrx.patient_label)}</p>
        <ul class="nrx-list">${nrx.lines.map((l) => `<li>${esc(l.name)} <b>× ${esc(l.qty)}</b></li>`).join("")}</ul>
        <div class="now-actions">
          <button class="btn primary big" id="btn-confirm-now" ${ui.pickerBusy ? "disabled" : ""}>${ui.pickerBusy || "Create and open"}</button>
          <button class="btn ghost" data-act="nrx-voice-cancel">Cancel</button>
          <span class="or">or say <q>Haan</q></span>
        </div>
      </div>`;
  } else if (conf) {
    main = `
      <div class="now confirm" role="status">
        <div class="now-label">Check and confirm</div>
        <p class="now-text">${esc(conf.spoken_readback)}</p>
        <div class="now-actions">
          <button class="btn primary big" id="btn-confirm-now" ${ui.pickerBusy ? "disabled" : ""}>${ui.pickerBusy || "Confirm"}</button>
          <span class="or">or say <q>Haan</q></span>
        </div>
      </div>`;
  } else if (obligation) {
    const kind = obligation.kind;
    main = `
      <div class="now ${kind === "H1" ? "h1" : "cold"}" role="status">
        <div class="now-label">${esc(OBLIGATION_TITLE[kind] || "Required step")} first</div>
        <p class="now-text">${esc(obligation.instruction)}</p>
        ${obligation.needs_redelivery ? `<p class="now-note">You were interrupted, so this step was repeated. No pick is saved until it's done.</p>` : ""}
        <div class="now-actions">
          ${ACK_PHRASE[kind] ? `<button class="btn primary big" data-ack="${esc(kind)}" ${ui.pickerBusy ? "disabled" : ""}>${ui.pickerBusy || "Mark as done"}</button><span class="or">or say <q>${esc(ACK_PHRASE[kind])}</q></span>` : ""}
        </div>
      </div>`;
  } else if (myHeld.length) {
    const a = myHeld[0];
    main = `
      <div class="now held" role="status">
        <div class="now-label">Waiting for the pharmacist</div>
        <p class="now-text">${esc(a.bundle?.drug_name || "This item")} × ${esc(a.bundle?.quantity ?? "")} is held for approval. Carry on with the other items; you'll hear when it's decided.</p>
      </div>`;
  } else if (card && card.all_done && !card.bill_id) {
    main = `
      <div class="now done" role="status">
        <div class="now-label">All items picked</div>
        <p class="now-text">Take the basket to the counter for billing.</p>
      </div>`;
  } else if (card && !card.bill_id) {
    main = `
      <div class="now next" role="status">
        <div class="now-label">Next</div>
        <p class="now-text">Say the medicine, strength and strips, like <q>Paracetamol 650 do strip</q>. Customer doesn't want one? Say <q>… nahi chahiye</q>.</p>
      </div>`;
  }

  const undoBar = undo
    ? `<div class="undo-bar">
        <span>Picked <span class="code">${esc(undo.pick_id)}</span>. You can undo for 60 seconds.</span>
        <button class="btn ghost small" id="btn-undo-now">Undo</button>
      </div>`
    : "";
  return main + undoBar;
}

function renderConversation() {
  const msgs = ui.messages;
  const lastAgent = [...msgs].reverse().find((m) => m.role !== "user");
  const lastUser = [...msgs].reverse().find((m) => m.role === "user");

  if (ui.showChat) {
    return `
      <section class="talk">
        <div class="talk-head">
          <h2>Conversation</h2>
          <button class="link" id="btn-chat-toggle">Show less</button>
        </div>
        <div class="chat" id="chat-box">
          ${msgs
            .map(
              (m) => `
            <div class="bubble ${m.role}${m.bystander ? " bystander" : ""}">
              <div class="who-said">${m.role === "user" ? (m.bystander ? "Customer nearby" : "You") : m.role === "system" ? "Connection" : "Shiftmate"}</div>
              ${esc(m.text)}
            </div>`
            )
            .join("")}
        </div>
      </section>`;
  }
  return `
    <section class="talk">
      ${lastUser ? `<div class="heard">You said <q>${esc(lastUser.text)}</q>${lastUser.bystander ? " (marked as a customer's voice)" : ""}</div>` : ""}
      ${lastAgent ? `<div class="said ${lastAgent.role}">${esc(lastAgent.text)}</div>` : ""}
      ${msgs.length > 2 ? `<button class="link" id="btn-chat-toggle">Show the whole conversation</button>` : ""}
    </section>`;
}

function renderMicDock() {
  const listening = ui.micActive;
  const ptt = ui.pttMode && listening;
  return `
    <div class="dock" role="region" aria-label="Voice controls">
      <div class="dock-inner">
        ${
          ui.showType
            ? `<form class="type-row" id="utterance-form">
                <label class="sr-only" for="utterance-input">Type what you would say</label>
                <input type="text" id="utterance-input" placeholder="Type what you'd say, e.g. Paracetamol 650 do strip" autocomplete="off">
                <button type="submit" class="btn primary">Send</button>
                <button type="button" class="btn ghost" id="btn-type-close" aria-label="Close typing">Close</button>
              </form>`
            : `
          <button class="kbd-btn" id="btn-type" aria-label="Type instead of speaking" title="Type instead of speaking">
            <svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><rect x="2.5" y="6" width="19" height="12" rx="2" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M6 10h1M9 10h1M12 10h1M15 10h1M18 10h0.5M7 14h10" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>
          </button>
          ${
            ptt
              ? `<button class="mic ${ui.pttHeld ? "on" : ""}" id="btn-ptt" aria-label="Hold to talk">
                   <svg viewBox="0 0 24 24" width="30" height="30" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3" fill="currentColor"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21" stroke="currentColor" stroke-width="1.8" fill="none" stroke-linecap="round"/></svg>
                 </button>`
              : `<button class="mic ${listening ? "on" : ""}" id="btn-mic" aria-pressed="${listening}" aria-label="${listening ? "Stop listening" : "Start listening"}">
                   <svg viewBox="0 0 24 24" width="30" height="30" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3" fill="currentColor"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21" stroke="currentColor" stroke-width="1.8" fill="none" stroke-linecap="round"/></svg>
                 </button>`
          }
          <div class="mic-label">
            <b>${ptt ? (ui.pttHeld ? "Listening" : "Hold to talk") : listening ? "Listening" : "Tap to talk"}</b>
            <span>${listening ? (ptt ? `<button class="link" id="btn-mic">Turn mic off</button>` : "Tap again to stop") : "Hands-free after the first tap"}</span>
            <span class="level" aria-hidden="true"><span id="vad-bar-fill" style="width:${ui.vadLevel}%"></span></span>
          </div>`
        }
      </div>
    </div>`;
}

function renderDemoPanel(snap) {
  return `
    <aside class="demo" aria-label="Demo controls">
      <div class="demo-head">
        <h2>Demo script</h2>
        <p>Tap a line to send it as if spoken. It runs RX-1042 for Ramesh, then the safety cases.</p>
      </div>
      <ol class="script">
        ${DEMO_CHIPS.map(
          (c, i) => `
          <li><button class="script-line" data-chip="${i}">
            <span class="s-label">${esc(c.label)}${c.barge ? " <em>(interrupts)</em>" : ""}</span>
            <span class="s-say">${esc(c.say)}</span>
          </button></li>`
        ).join("")}
      </ol>

      <h3>Test conditions</h3>
      <div class="switches">
        ${toggle("chk-tts", ui.ttsEnabled, "Speak replies aloud", "Uses the browser voice when Gemini Live is off")}
        ${toggle("chk-ptt", ui.pttMode, "Push to talk", "For loud counters: sends audio only while held")}
        ${toggle("chk-bystander", ui.bystanderMode, "A customer is speaking", "Their voice must never place a pick (rule R2)")}
        ${toggle("chk-2nd-mismatch", ui.secondListenerMismatch, "Second listener hears a different drug", "The pick is not saved when the two disagree")}
        ${toggle("chk-store-down", !!snap?.simulate_store_outage, "Stock system is down", "Picks queue up and sync when it's back")}
      </div>
      <button class="btn ghost small" id="btn-barge-send" title="Sends a pick while the agent is talking">Send an interruption</button>
    </aside>`;
}

function toggle(id, on, label, help) {
  return `
    <label class="switch">
      <input type="checkbox" id="${id}" ${on ? "checked" : ""}>
      <span class="track" aria-hidden="true"></span>
      <span class="sw-text"><b>${esc(label)}</b><span>${esc(help)}</span></span>
    </label>`;
}

// --- Pharmacist (counter) ---

function renderCounter() {
  if (!ui.counterToken || ui.counterError) return renderLogin("Counter sign-in");
  const mode = ui.counterMode || "board";
  const head = `
    <div class="counter-head">
      <h1 class="page-title">Counter</h1>
      <div class="btn-row">
        <button class="btn ${mode === "new_rx" ? "primary" : "ghost"} big" data-act="open-new-rx">New prescription</button>
        <button class="btn ${mode === "sale" ? "primary" : "ghost"} big" data-act="open-sale">Quick sale</button>
        <button class="btn ${owner.open ? "primary" : "ghost"} big owner-btn" data-act="owner-toggle" aria-pressed="${owner.open}">
          <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3" fill="currentColor"/><path d="M6 11a6 6 0 0 0 12 0M12 17v4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>
          ${owner.open ? "Stop asking" : "Ask about the shop"}
        </button>
      </div>
    </div>
    ${owner.open ? renderOwnerPanel() : ""}`;
  if (mode === "new_rx") return head + renderNewRx();
  if (mode === "sale") return head + renderSale();
  return head + renderBoard();
}

function renderBoard() {
  const view = ui.counterView || {};
  const board = view.rx_board || [];
  const approvals = view.approvals || [];
  const open = approvals.filter(isOpen);
  const bills = view.bills || [];

  // Default selection: something that needs the pharmacist, else the first Rx
  if (!ui.selectedRx || !board.some((c) => c.rx_id === ui.selectedRx)) {
    const pick =
      board.find((c) => open.some((a) => a.bundle?.rx_id === c.rx_id)) ||
      board.find((c) => c.picks.length && !c.bill_id) ||
      board[0];
    ui.selectedRx = pick ? pick.rx_id : null;
  }
  const sel = board.find((c) => c.rx_id === ui.selectedRx);
  const phoneDetail = isPhone() && ui.phoneRxOpen && sel;
  const today = view.today || { bills: 0, total_inr: 0 };

  return `
    ${phoneDetail ? `<button class="back-link" data-act="phone-back">All prescriptions</button>` : ""}
    ${ui.counterNotice ? `<div class="notice ok">${esc(ui.counterNotice)} <button class="link" data-act="notice-close">Dismiss</button></div>` : ""}
    ${(phoneDetail ? open.filter((a) => a.bundle?.rx_id === sel.rx_id) : open).length ? `
      <section class="decisions" aria-label="Needs your decision">
        <h2>Needs your decision <span class="n">${open.length}</span></h2>
        ${(phoneDetail ? open.filter((a) => a.bundle?.rx_id === sel.rx_id) : open).map((a) => renderDecision(a, board)).join("")}
      </section>` : ""}

    <div class="counter-grid ${phoneDetail ? "phone-detail" : ""}">
      <section class="rx-list" aria-label="Prescriptions">
        <div class="list-head">
          <h2>Prescriptions</h2>
          <span class="live ${ui.counterLive ? "on" : ""}" title="${ui.counterLive ? "Updates appear the moment a pick is saved" : "Reconnecting"}"><span class="dot"></span>${ui.counterLive ? "Live" : "Reconnecting"}</span>
        </div>
        <ul>
          ${board
            .map((c) => {
              const st = rxStatusText(c, approvals);
              return `
            <li>
              <button class="rx-row ${c.rx_id === ui.selectedRx ? "on" : ""}" data-select-rx="${esc(c.rx_id)}" aria-current="${c.rx_id === ui.selectedRx}">
                <span class="r-main">
                  <span class="r-patient">${esc(c.patient_label)}</span>
                  <span class="r-meta"><span class="code">${esc(c.rx_id)}</span> Token ${esc(c.token)}${pickerMade(c) ? ` <span class="mini src">From ${esc(firstName(c.created_by))}'s phone</span>` : ""}</span>
                </span>
                ${blister(c, approvals, "sm")}
                <span class="r-status ${st.cls}">${st.text}</span>
              </button>
            </li>`;
            })
            .join("")}
        </ul>
        <div class="today">
          <div><b>${today.bills}</b> bill${today.bills === 1 ? "" : "s"} today</div>
          <div><b>${inr(today.total_inr)}</b> billed</div>
        </div>
      </section>

      <section class="rx-detail" aria-label="Selected prescription">
        ${sel ? renderRxDetail(sel, approvals, bills) : `<p class="hint">Select a prescription.</p>`}
      </section>
    </div>

    ${renderCounterExtras(view)}
  `;
}

const pickerMade = (c) => String(c.source || "").startsWith("picker");
const firstName = (n) => String(n || "").split(" ")[0];

function renderDecision(a, board) {
  const b = a.bundle || {};
  const ev = a.evidence_links || {};
  const rx = board.find((c) => c.rx_id === b.rx_id);
  const who = rx?.assigned_to || a.picker_id || "The picker";
  const tokenQ = encodeURIComponent(ui.counterToken);
  const showEv = ui.openEvidence?.[a.approval_id];
  const isAdvice = a.kind === "ADVICE";
  return `
    <article class="decision ${isAdvice ? "advice" : "hold"}">
      <div class="d-main">
        <div class="d-what">
          ${isAdvice ? `<h3>Question from ${esc(who)}</h3><p class="d-q">${esc(b.question)}</p>`
            : `<h3>${esc(b.drug_name)} × ${esc(b.quantity)} ${esc(b.unit || "")}</h3>
               <p class="d-for">For ${esc(rx?.patient_label || "")} on <span class="code">${esc(b.rx_id)}</span>. Batch <span class="code">${esc(b.batch_id)}</span>, expires ${esc(b.expiry_label)}.</p>`}
          <p class="d-why">${esc((a.reasons || []).join(" "))}</p>
          ${ev.picker_utterance ? `<p class="d-said">${esc(who)} said <q>${esc(ev.picker_utterance)}</q></p>` : ""}
          <button class="link" data-evidence="${esc(a.approval_id)}">${showEv ? "Hide evidence" : "Show evidence"}</button>
          ${
            showEv
              ? `<dl class="evidence">
                  ${ev.rx_record ? `<dt>Prescription</dt><dd>${esc(ev.rx_record)}</dd>` : ""}
                  ${ev.batch_snapshot ? `<dt>Stock</dt><dd>${esc(ev.batch_snapshot)}</dd>` : ""}
                  ${ev.compliance_acked ? `<dt>Steps done</dt><dd>${esc((ev.compliance_acked || []).join(", ") || "None")}</dd>` : ""}
                  ${ev.drug_match ? `<dt>Matched by</dt><dd>${esc(ev.drug_match)}</dd>` : ""}
                  ${ev.second_listener ? `<dt>Second listener</dt><dd>${esc(ev.second_listener)}${ev.second_listener_independent ? " (independent)" : ""}</dd>` : ""}
                  ${(b.warnings || []).length ? `<dt>Warnings given</dt><dd>${b.warnings.map(esc).join("; ")}</dd>` : ""}
                  <dt>Reference</dt><dd><span class="code">${esc(a.approval_id)}</span>${ev.trace_id ? `, trace <span class="code">${esc(ev.trace_id)}</span>` : ""}</dd>
                  ${ev.audio_clip_id ? `<dt>Recording</dt><dd><audio controls preload="none" src="/api/counter/evidence/${esc(a.approval_id)}?token=${tokenQ}"></audio></dd>` : ""}
                </dl>`
              : ""
          }
        </div>
        <div class="d-act">
          <label class="sr-only" for="note-${esc(a.approval_id)}">Note for the picker</label>
          <input type="text" id="note-${esc(a.approval_id)}" placeholder="${isAdvice ? "Your answer to the picker" : "Note (optional)"}">
          <div class="d-btns">
            <button class="btn primary btn-sup-approve" data-id="${esc(a.approval_id)}" ${ui.busy[a.approval_id] ? "disabled" : ""}>${ui.busy[a.approval_id] || (isAdvice ? "Send answer" : "Approve and deduct stock")}</button>
            <button class="btn danger-ghost btn-sup-reject" data-id="${esc(a.approval_id)}" ${ui.busy[a.approval_id] ? "disabled" : ""}>${isAdvice ? "Tell them not to give it" : "Reject"}</button>
          </div>
        </div>
      </div>
    </article>`;
}

function renderRxDetail(c, approvals, bills) {
  const bill = bills.find((b) => b.rx_id === c.rx_id) || (ui.lastBill && ui.lastBill.rx_id === c.rx_id ? ui.lastBill : null);
  const heldHere = approvals.filter((a) => isOpen(a) && a.bundle?.rx_id === c.rx_id);
  const blocked = heldHere.length
    ? "Approve or reject the held item above first."
    : c.being_read_back
    ? "The picker is confirming an item right now."
    : !c.picks.length
    ? "Nothing has been picked yet."
    : "";
  const canBill = !c.bill_id && !blocked;
  const missing = c.lines.filter((l) => l.remaining > 0 && !l.declined).length;

  return `
    <div class="detail-head">
      <div>
        <h2>${esc(c.patient_label)}</h2>
        <div class="rx-meta"><span class="code">${esc(c.rx_id)}</span> Token ${esc(c.token)}${c.prescriber && c.prescriber !== "Not given" ? `, ${esc(c.prescriber)}` : ""}. Picked by ${esc(c.assigned_to || "nobody yet")}${String(c.assigned_to || "").endsWith(".") ? "" : "."}</div>
        ${pickerMade(c) ? `<div class="src-note">Made on ${esc(c.created_by)}'s phone${c.source === "picker_voice" ? " by voice" : ""}. Check it against the paper parchi before billing.</div>` : ""}
      </div>
      ${blister(c, approvals, "lg")}
    </div>

    <table class="items cards">
      <thead><tr><th scope="col">Medicine</th><th scope="col" class="num">Prescribed</th><th scope="col" class="num">Picked</th><th scope="col">Batch and expiry</th><th scope="col"><span class="sr-only">Actions</span></th></tr></thead>
      <tbody>
        ${c.lines
          .map((l) => {
            const picks = c.picks.filter((p) => p.drug_id === l.drug_id);
            const st = lineState(l, c, approvals);
            return `
          <tr class="${st}">
            <td class="c-full"><span class="dname">${esc(l.name)}</span>${drugTags(l)}${st === "declined" ? `<div class="declined-note">Customer didn't want it${c.bill_id ? "" : `. <button class="link" data-act="rm-undo" data-rx="${esc(c.rx_id)}" data-drug="${esc(l.drug_id)}">Put it back on the list</button>`}</div>` : ""}</td>
            <td class="num" data-label="Prescribed">${l.qty_prescribed}</td>
            <td class="num" data-label="Picked"><b>${st === "declined" ? "–" : l.qty_picked}</b>${st === "held" ? ` <span class="mini held">held</span>` : ""}</td>
            <td data-label="Batch">${picks.length ? picks.map((p) => `<span class="code">${esc(p.batch_id)}</span> ${esc(p.expiry_label)}`).join("<br>") : `<span class="muted">${st === "declined" ? "" : "Not picked"}</span>`}</td>
            <td class="act-cell c-full">${c.bill_id || st === "declined" || st === "held" ? "" : lineActions(c, l, st, "counter")}</td>
          </tr>`;
          })
          .join("")}
      </tbody>
    </table>

    ${
      bill
        ? renderBill(bill)
        : `
      <div class="bill-bar">
        <div class="bill-why">${
          blocked
            ? esc(blocked)
            : missing
            ? `${missing} medicine${missing === 1 ? "" : "s"} not picked. The bill will list ${missing === 1 ? "it" : "them"} as not supplied.`
            : "Everything is picked. Check the basket against this list, then bill."
        }</div>
        <button class="btn primary big btn-bill" data-rx="${esc(c.rx_id)}" ${canBill && !ui.busy[`bill:${c.rx_id}`] ? "" : "disabled"}>${ui.busy[`bill:${c.rx_id}`] || (missing && canBill ? "Bill what's picked" : "Verify and bill")}</button>
      </div>`
    }
    ${ui.billMsg && ui.billMsg.startsWith(c.rx_id) ? `<p class="error">${esc(ui.billMsg)}</p>` : ""}
  `;
}

// Who picked a prescription bill (or sold a quick sale), as stored with the bill
function billStaff(b) {
  const names = (b && b.picked_by) || [];
  if (names.length) return names.join(", ");
  const fromLines = [...new Set((b?.lines || []).map((l) => l.picked_by).filter(Boolean))];
  return fromLines.join(", ");
}

function renderBill(b) {
  if (!b) return "";
  if (b.kind === "COUNTER") {
    return `
    <div class="receipt">
      <div class="receipt-head">
        <h3>Bill <span class="code">${esc(b.bill_id)}</span></h3>
        <span class="muted">Quick sale${b.patient_label ? `, ${esc(b.patient_label)}` : ""}</span>
      </div>
      <div class="bill-staff"><span>Sold by <b>${esc(billStaff(b) || b.pharmacist || "Counter")}</b></span></div>
      <table>
        <thead><tr><th scope="col">Medicine</th><th scope="col" class="hide-phone">Batch</th><th scope="col" class="num">Qty</th><th scope="col" class="num hide-phone">MRP</th><th scope="col" class="num">Amount</th></tr></thead>
        <tbody>
          ${b.lines.map((l) => `<tr><td>${esc(l.drug_name)}</td><td class="hide-phone"><span class="code">${esc(l.batch_id)}</span> ${esc(l.expiry_label)}</td><td class="num">${l.qty}${l.unit === "unit" ? " tabs" : ""}</td><td class="num hide-phone">${inr(l.mrp_inr)}</td><td class="num">${inr(l.amount_inr)}</td></tr>`).join("")}
        </tbody>
      </table>
      <div class="totals"><span>Includes GST ${inr(b.gst_inr)}</span><span class="grand">Total ${inr(b.total_inr)}</span></div>
    </div>`;
  }
  return `
    <div class="receipt">
      <div class="receipt-head">
        <h3>Bill <span class="code">${esc(b.bill_id)}</span></h3>
        <span class="muted">${esc(b.pharmacist)}${b.pharmacist_reg ? `, reg. ${esc(b.pharmacist_reg)}` : ""}</span>
      </div>
      <div class="bill-staff"><span>Picked by <b>${esc(billStaff(b) || "not recorded")}</b></span><span>Billed by <b>${esc(b.pharmacist || "")}</b></span></div>
      <table>
        <thead><tr><th scope="col">Medicine</th><th scope="col" class="hide-phone">Picked by</th><th scope="col" class="hide-phone">Batch</th><th scope="col" class="num">Qty</th><th scope="col" class="num hide-phone">Rate</th><th scope="col" class="num hide-phone">GST</th><th scope="col" class="num">Amount</th></tr></thead>
        <tbody>
          ${b.lines.map((l) => `<tr><td>${esc(l.drug_name)}</td><td class="hide-phone">${esc(l.picked_by || "")}</td><td class="hide-phone"><span class="code">${esc(l.batch_id)}</span> ${esc(l.expiry_label)}</td><td class="num">${l.qty}</td><td class="num hide-phone">${inr(l.unit_price_inr)}</td><td class="num hide-phone">${l.gst_pct}%</td><td class="num">${inr(l.amount_inr)}</td></tr>`).join("")}
        </tbody>
      </table>
      <div class="totals">
        <span>Subtotal ${inr(b.subtotal_inr)}</span><span>GST ${inr(b.gst_inr)}</span><span class="grand">Total ${inr(b.total_inr)}</span>
      </div>
      ${(b.not_supplied || []).length ? `<p class="not-supplied">Not supplied, tell the patient: ${b.not_supplied.map((n) => `${esc(n.name)} × ${n.qty}`).join(", ")}</p>` : ""}
      ${ui.billMsg && ui.billMsg.startsWith(b.bill_id) ? `<p class="muted">${esc(ui.billMsg)}</p>` : ""}
    </div>`;
}

function renderCounterExtras(view) {
  const alerts = (view.alerts || []).slice().reverse();
  const fails = Object.entries(view.failures_last_hour || {});
  const resolved = (view.approvals || []).filter((a) => !isOpen(a)).slice().reverse();
  if (!alerts.length && !fails.length && !resolved.length && !(view.outbox_backlog > 0)) return "";
  return `
    <section class="extras">
      ${alerts.length ? `
        <div class="extra">
          <h3>Alerts</h3>
          <ul>${alerts.map((a) => `<li><span class="sev ${esc(String(a.severity).toLowerCase())}">${esc(a.severity)}</span> ${esc(a.message)}</li>`).join("")}</ul>
        </div>` : ""}
      ${resolved.length ? `
        <div class="extra">
          <h3>Decided today</h3>
          <ul>${resolved.map((a) => `<li><span class="mini ${a.status === "APPROVED" ? "done" : "bad"}">${a.status === "APPROVED" ? "Approved" : "Rejected"}</span> ${esc(a.bundle?.drug_name || a.bundle?.question || a.approval_id)}${a.supervisor_note ? `: ${esc(a.supervisor_note)}` : ""}</li>`).join("")}</ul>
        </div>` : ""}
      ${fails.length || view.outbox_backlog > 0 ? `
        <div class="extra">
          <h3>System problems, last hour</h3>
          <ul>
            ${view.outbox_backlog > 0 ? `<li>${view.outbox_backlog} pick(s) waiting to sync to stock</li>` : ""}
            ${fails.map(([k, v]) => `<li><span class="code">${esc(k)}</span> × ${v}</li>`).join("")}
          </ul>
        </div>` : ""}
    </section>`;
}

// --- Insights (metrics, safety tests, audit, learning) ---

function renderInsights(snap) {
  const m = snap?.metrics || {};
  const pf = m.prefetch || {};
  const r = ui.evalResult;
  const mem = snap?.memory || {};
  const audit = (snap?.audit_log || []).slice().reverse();
  const timeline = (snap?.timeline || []).slice().reverse();
  const fails = Object.entries(m.failures || {});
  const sec = ui.insightsTab || "overview";

  const subnav = [
    ["overview", "Overview"],
    ["safety", "Safety tests"],
    ["activity", "Activity log"],
    ["learning", "Learned names"]
  ];

  return `
    <nav class="subnav" aria-label="Insights sections">
      ${subnav.map(([k, label]) => `<button class="sub-btn ${sec === k ? "on" : ""}" data-insights="${k}">${label}</button>`).join("")}
    </nav>

    ${
      sec === "overview"
        ? `
      <section class="stats">
        ${stat("Response time", `${m.p50_latency_ms ?? 0} ms`, `Typical. Slowest 5%: ${m.p95_latency_ms ?? 0} ms`)}
        ${stat("Estimated cost", `₹${m.estimated_inr_per_tx ?? 0}`, "Gemini Live audio per prescription")}
        ${stat("Drugs understood", `${m.entity_accuracy_pct ?? 100}%`, "Drug and Rx names resolved correctly")}
        ${stat("Picks saved", m.completed_transactions ?? 0, `${m.human_interventions ?? 0} sent to the pharmacist`)}
        ${stat("Data ready in advance", `${pf.hit_rate_pct ?? 100}%`, `${pf.ms_saved_total ?? 0} ms of stock lookups saved`)}
        ${stat("Steps repeated after interruptions", m.safety_redeliveries ?? 0, "Compliance steps re-read when cut off")}
      </section>
      <section class="panel">
        <h2>Per prescription</h2>
        <dl class="facts">
          <dt>Turns</dt><dd>${m.turns_per_job ?? 0}</dd>
          <dt>Tool calls</dt><dd>${m.tool_calls_per_job ?? 0} (${m.dedup_hits ?? 0} repeats skipped, ${m.loop_stops ?? 0} loops stopped)</dd>
          <dt>Agent speaking time</dt><dd>${m.agent_speech_sec_per_job ?? 0} s${m.agent_speech_is_estimate ? " (estimated in the simulator)" : ""}</dd>
          <dt>Made-up facts caught</dt><dd>${m.grounding_violations ?? 0}</dd>
          <dt>Fallbacks used</dt><dd>${fails.length ? fails.map(([k, v]) => `<span class="code">${esc(k)}</span> × ${v}`).join(", ") : "None"}</dd>
        </dl>
      </section>`
        : ""
    }

    ${
      sec === "safety"
        ? `
      <section class="panel">
        <div class="panel-head">
          <div>
            <h2>Safety tests</h2>
            <p class="hint">Replays picks spoken in mixed Hindi, Tamil and English, look-alike drugs, expired batches, over-dispensing, interrupted compliance steps, double billing, stock outages and attack phrases, 3 times each, through the real rules and stock code.</p>
          </div>
          <button class="btn primary" id="btn-run-eval" ${ui.evalRunning ? "disabled" : ""}>${ui.evalRunning ? "Running…" : r ? "Run again" : "Run the tests"}</button>
        </div>
        ${
          r
            ? `
          <p class="score"><b>${r.overall_pass_hat_k_pct}%</b> of scenarios passed all 3 runs</p>
          <table class="items">
            <thead><tr><th scope="col">Scenario</th><th scope="col" class="num">Runs passed</th><th scope="col">Result</th></tr></thead>
            <tbody>
              ${r.scenarios
                .map(
                  (s) => `<tr><td>${esc(s.scenario)}${s.failures && s.failures.length ? `<div class="muted small">${esc(s.failures[0])}</div>` : ""}</td><td class="num">${s.passes} of ${s.runs_k}</td><td><span class="mini ${s.pass_hat_k === 1 ? "done" : "bad"}">${s.pass_hat_k === 1 ? "Pass" : "Fail"}</span></td></tr>`
                )
                .join("")}
            </tbody>
          </table>
          <p class="muted small">${esc(r.methodology_note || "")} The plain-model figure (${r.plain_model_reference_illustrative_pct ?? "n/a"}%) is a design estimate, not a measured run.</p>`
            : `<p class="hint">Not run yet in this session.</p>`
        }
      </section>`
        : ""
    }

    ${
      sec === "activity"
        ? `
      <div class="two">
        <section class="panel">
          <h2>What Shiftmate did</h2>
          <p class="hint">Each step of the last turns for this picker, with timing.</p>
          ${
            timeline.length === 0
              ? `<p class="hint">Nothing yet. Open a prescription on the Picker screen.</p>`
              : `<ol class="trace">${timeline
                  .map((t) => {
                    const cls = /DENY/.test(t.badge) ? "bad" : /HOLD|SAFETY|HUMAN/.test(t.badge) ? "held" : /OK|HIT/.test(t.badge) ? "done" : "";
                    return `<li class="${cls}"><span class="t-stage">${esc(humanStage(t.stage))}</span><span class="t-ms">${t.latency_ms} ms</span><span class="t-detail">${esc(t.detail)}</span></li>`;
                  })
                  .join("")}</ol>`
          }
        </section>
        <section class="panel">
          <h2>Rule decisions</h2>
          <p class="hint">Every pick that was allowed, held or refused, with the rule that decided it.</p>
          ${
            audit.length === 0
              ? `<p class="hint">No decisions yet.</p>`
              : `<table class="items audit">
                  <thead><tr><th scope="col">Decision</th><th scope="col">Rule</th><th scope="col">Reason</th></tr></thead>
                  <tbody>${audit
                    .map(
                      (a) => `<tr><td><span class="mini ${a.decision === "DENY" ? "bad" : a.decision === "ALLOW" ? "done" : "held"}">${a.decision === "DENY" ? "Refused" : a.decision === "ALLOW" ? "Allowed" : "Held"}</span></td><td><span class="code">${esc(a.rule_id)}</span></td><td>${esc(a.reason)}<div class="muted small">Hash <span class="code">${esc(a.args_hash)}</span></div></td></tr>`
                    )
                    .join("")}</tbody>
                </table>`
          }
        </section>
      </div>`
        : ""
    }

    ${sec === "learning" ? renderLearning(mem) : ""}
  `;
}

// Trace stages are engineering names (COMMITTED_TO_STORE, POLICY_DENY (R12)): show them in plain words
const STAGE_WORDS = {
  COMMITTED_TO_STORE: "Saved to stock",
  HOLD_FOR_CONFIRMATION: "Read back for confirmation",
  PHARMACIST_QUEUE: "Sent to the pharmacist",
  POLICY_DENY: "Refused by a rule",
  POLICY_HOLD: "Held by a rule",
  POLICY_OK: "Rules passed",
  PREFETCH_PREWARM: "Prescriptions loaded in advance",
  CACHE_HIT: "Answered from loaded data"
};
function humanStage(stage) {
  const m = String(stage || "").match(/^([A-Z_]+)(.*)$/);
  if (!m) return stage;
  const words = STAGE_WORDS[m[1]] || m[1].toLowerCase().replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
  return words + m[2];
}

function stat(label, value, note) {
  return `<div class="stat"><div class="s-label">${esc(label)}</div><div class="s-value">${esc(value)}</div><div class="s-note">${esc(note)}</div></div>`;
}

function renderLearning(mem) {
  const nick = [];
  for (const [pickerId, entries] of Object.entries(mem.nicknames || {})) {
    for (const [phrase, v] of Object.entries(entries || {})) nick.push({ pickerId, phrase, ...v });
  }
  const corr = [];
  for (const [pickerId, list] of Object.entries(mem.corrections || {})) {
    for (const c of list || []) corr.push({ pickerId, ...c });
  }
  const who = (id) => ({ pick_ramesh: "Ramesh", pick_murugan: "Murugan" }[id] || id);
  const res = ui.lastLearningResult;

  return `
    <section class="panel">
      <div class="panel-head">
        <div>
          <h2>Learned names <span class="muted">version ${mem.version ?? 1}</span></h2>
          <p class="hint">Shiftmate never changes what it knows during a shift. At the end of the shift, names that were confirmed are checked and added. Look-alike drugs are never learned as nicknames.</p>
        </div>
        <div class="btn-row">
          <button class="btn primary" id="btn-end-shift">End shift and learn</button>
          <button class="btn ghost" id="btn-rollback" ${mem.can_rollback ? "" : "disabled"}>Undo last update</button>
          <button class="btn ghost" id="btn-shift-summary">Shift summary</button>
        </div>
      </div>
      ${(mem.pending_shift_candidates ?? 0) ? `<p class="hint">${mem.pending_shift_candidates} new name(s) waiting for the end of the shift.</p>` : ""}
      ${res ? `<p class="ok-note">Update ${esc(res.new_version)} applied: ${res.applied_deltas.length} change(s) added, ${res.rejected_proposals.length} refused as unsafe or unconfirmed.</p>` : ""}
      ${renderShiftSummary()}
      <div class="two">
        <div>
          <h3>Nicknames pickers use</h3>
          ${
            nick.length
              ? `<table class="items"><thead><tr><th scope="col">They say</th><th scope="col">Means</th><th scope="col">Picker</th><th scope="col" class="num">Days confirmed</th></tr></thead><tbody>
                ${nick.map((n) => `<tr${n.active === false ? ' class="muted"' : ""}><td><q>${esc(n.phrase)}</q></td><td><span class="code">${esc(n.drug_id)}</span></td><td>${esc(who(n.pickerId))}</td><td class="num">${esc(n.confirmed_days ?? "")}</td></tr>`).join("")}
              </tbody></table>`
              : `<p class="hint">None yet.</p>`
          }
        </div>
        <div>
          <h3>Mishearings corrected</h3>
          ${
            corr.length
              ? `<table class="items"><thead><tr><th scope="col">Heard</th><th scope="col">Meant</th><th scope="col">Picker</th><th scope="col" class="num">Times</th></tr></thead><tbody>
                ${corr.map((c) => `<tr><td><q>${esc(c.heard)}</q></td><td><span class="code">${esc(c.meant)}</span></td><td>${esc(who(c.pickerId))}</td><td class="num">${esc(c.count ?? "")}</td></tr>`).join("")}
              </tbody></table>`
              : `<p class="hint">None yet.</p>`
          }
        </div>
      </div>
    </section>`;
}

function renderShiftSummary() {
  const s = ui.shiftSummary;
  if (!s) return "";
  return `
    <div class="summary">
      <h3>Shift summary for the ${esc(s.manager.audience)}</h3>
      <p class="pre">${esc(s.manager.text)}</p>
      ${(s.technicians || [])
        .map(
          (t, i) => `
        <div class="summary-person">
          <div><b>${esc(t.name)}</b> <span class="muted">in ${esc({ Hinglish: "Hindi", Tanglish: "Tamil" }[t.language] || t.language)}, by ${esc(t.channel)}</span> <button class="link" data-speak-summary="${i}">Play</button></div>
          <p>${esc(t.text)}</p>
        </div>`
        )
        .join("")}
      <p class="muted small">Built only from the day's picks, bills, approvals and alerts. No AI model writes these numbers.</p>
    </div>`;
}


// ===================== Store operations UI (counter forms + owner screens) =====================

const PICKERS_FALLBACK = [
  { id: "pick_ramesh", name: "Ramesh Patil" },
  { id: "pick_murugan", name: "Murugan S." }
];

function storeState() {
  if (!ui.store) {
    ui.store = {
      section: "stock",
      stock: null, stockQ: "", expanded: {},
      bills: null, billQ: "", billFrom: "", billTo: "", billKind: "", billReturns: false, billSel: null, billDetail: null, retQty: {}, retReason: "",
      dayDate: todayLocal(), day: null,
      expDays: 30, expiry: null, confirmSR: null,
      form: null, formMsg: "", formErr: ""
    };
  }
  return ui.store;
}

function todayLocal() {
  const d = new Date();
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
}

const fmtTime = (ts) => new Date(ts * 1000).toLocaleString("en-IN", { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
const fmtDay = (iso) => new Date(iso + "T12:00:00").toLocaleDateString("en-IN", { weekday: "long", day: "numeric", month: "long", year: "numeric" });

async function api(path, body, method) {
  const resp = await fetch(path, {
    method: method || (body ? "POST" : "GET"),
    headers: counterHeaders(),
    body: body ? JSON.stringify(body) : undefined
  });
  let data = {};
  try { data = await resp.json(); } catch (_) {}
  if (resp.status === 401) { ui.counterError = "Counter token rejected."; render(); throw new Error("Sign in again"); }
  if (!resp.ok) throw new Error(data.detail || `Request failed (${resp.status})`);
  return data;
}

// Catalogue for search boxes (counter forms + stock)
async function loadCatalog(force = false) {
  if (ui.catalog && !force) return ui.catalog;
  const d = await api("/api/store/stock");
  ui.catalog = d.items;
  ui.pickers = d.pickers?.length ? d.pickers : PICKERS_FALLBACK;
  return ui.catalog;
}

function searchCatalog(q, limit = 8) {
  const words = String(q || "").toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length || !ui.catalog) return [];
  return ui.catalog
    .filter((d) => {
      const hay = `${d.name} ${d.generic || ""} ${d.drug_id}`.toLowerCase();
      return words.every((w) => hay.includes(w));
    })
    .slice(0, limit);
}

// Browser voice typing (Chrome / Edge). Result text goes to the server's drug parser, never straight into stock.
function dictate(key, onText) {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) {
    ui.toast = "Voice typing needs Chrome or Edge. You can type instead.";
    render();
    return;
  }
  if (ui.dictating) return;
  const rec = new SR();
  rec.lang = (ui.snapshot?.picker?.language_mode === "Tanglish") ? "en-IN" : "hi-IN";
  rec.interimResults = false;
  rec.maxAlternatives = 1;
  rec.onresult = (e) => {
    const text = e.results[0][0].transcript;
    if (text) onText(text);
  };
  rec.onerror = (e) => { ui.toast = e.error === "not-allowed" ? "Allow the microphone to use voice typing." : "Didn't catch that. Try again."; };
  rec.onend = () => { ui.dictating = null; render(); };
  ui.dictating = key;
  render();
  try { rec.start(); } catch (_) { ui.dictating = null; }
}

const micIcon = `<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3" fill="currentColor"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21" stroke="currentColor" stroke-width="1.8" fill="none" stroke-linecap="round"/></svg>`;

function dictateBtn(key, label) {
  const on = ui.dictating === key;
  return `<button type="button" class="btn ghost dictate ${on ? "on" : ""}" data-dictate="${key}" aria-pressed="${on}">${micIcon}${on ? "Listening…" : esc(label)}</button>`;
}

// Demo only: the server shares the counter token so hackathon reviewers can sign in. Off in a real shop.
let reviewerToken = null;
let reviewerTokenAsked = false;
async function loadReviewerToken() {
  if (reviewerTokenAsked) return;
  reviewerTokenAsked = true;
  try {
    const r = await fetch("/api/demo/reviewer-token");
    if (r.ok) { reviewerToken = (await r.json()).token || null; render(); }
  } catch (_) {}
}

function renderLogin(title) {
  loadReviewerToken();
  return `
    <section class="login">
      <h1>${esc(title)}</h1>
      <p>Billing, stock, approvals and the owner's questions happen here, never on a picker's phone. Sign in with the counter token.</p>
      <p class="login-note">In a real shop, this token is created for the owner when the app is set up. It is kept secret in Google Secret Manager and only the owner and pharmacist have it. Pickers' phones never get it.</p>
      ${ui.counterError ? `<p class="error">${esc(ui.counterError)}</p>` : ""}
      <form id="counter-token-form" class="login-row">
        <label class="sr-only" for="counter-token-input">Counter token</label>
        <input type="password" id="counter-token-input" placeholder="Counter token" autocomplete="off">
        <button type="submit" class="btn primary">Sign in</button>
      </form>
      ${reviewerToken ? `
      <div class="reviewer-box" role="note">
        <div class="rb-head">For hackathon reviewers</div>
        <p>So you can try the counter, this demo shows its token here. In a real shop it never appears on this screen.</p>
        <div class="rb-row">
          <code id="reviewer-token">${esc(reviewerToken)}</code>
          <button type="button" class="btn ghost small" id="btn-copy-token">Copy</button>
          <button type="button" class="btn primary small" id="btn-use-token">Sign in with it</button>
        </div>
      </div>` : ""}
    </section>`;
}

// ---------- Counter: new prescription ----------

// The same form serves the counter and the picker's phone (a customer can hand the parchi to either)
const nrxOnPicker = () => ui.tab === "picker";
function newRxState() {
  const key = nrxOnPicker() ? "newRxPicker" : "newRx";
  if (!ui[key]) ui[key] = { name: "", phone: "", doctor: "", assign: ui.pickerId || "pick_ramesh", lines: [], search: "", unresolved: [], done: null, err: "" };
  return ui[key];
}

async function pickerApi(path, body) {
  const resp = await fetch(`/api/picker/${SESSION_ID}/${path}?token=${encodeURIComponent(SESSION_TOKEN)}`, {
    method: body ? "POST" : "GET",
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined
  });
  let data = {};
  try { data = await resp.json(); } catch (_) {}
  if (!resp.ok) throw new Error(data.detail || `Request failed (${resp.status})`);
  return data;
}

// Search boxes on either screen: the counter uses its token, the picker its own session
function loadFormCatalog(force = false) {
  if (!nrxOnPicker()) return loadCatalog(force);
  if (ui.catalog && !force) return Promise.resolve(ui.catalog);
  return pickerApi("medicines").then((d) => { ui.catalog = d.items; ui.pickers = d.pickers?.length ? d.pickers : PICKERS_FALLBACK; return ui.catalog; });
}

function renderNewRx() {
  const f = newRxState();
  const onPicker = nrxOnPicker();
  if (f.done && !onPicker) {
    return `
      <section class="form-card done-card">
        <h2>Prescription ${esc(f.done.rx_id)} created</h2>
        <p>${esc(f.done.patient_label)}, token <b>${esc(f.done.token)}</b>. It's on ${esc(pickerName(f.done.assigned_to))}'s phone now.
        They can tap it or say <q>${esc(f.done.rx_id.replace("-", " "))} kholo</q>.</p>
        <div class="btn-row">
          <button class="btn primary" data-act="newrx-again">Start another</button>
          <button class="btn ghost" data-act="counter-board">Back to the counter</button>
        </div>
      </section>`;
  }
  const results = searchCatalog(f.search);
  return `
    <section class="form-card">
      <div class="form-head">
        <h2>New prescription</h2>
        <button class="btn ghost small" data-act="${onPicker ? "picker-new-rx-close" : "counter-board"}">Cancel</button>
      </div>
      ${onPicker ? `<p class="hint">Fill it in from the customer's parchi. It opens on your phone and shows on the counter.</p>` : ""}
      <div class="field-grid">
        <label class="field"><span>Customer name</span><input id="nrx-name" data-bound value="${esc(f.name)}" placeholder="e.g. Neha Gupta" autocomplete="off"></label>
        <label class="field"><span>Phone <em>optional</em></span><input id="nrx-phone" data-bound value="${esc(f.phone)}" inputmode="tel" placeholder="10-digit mobile" autocomplete="off"></label>
        <label class="field"><span>Doctor</span><input id="nrx-doctor" data-bound value="${esc(f.doctor)}" placeholder="e.g. Dr. R. Gupta" autocomplete="off"></label>
        ${onPicker ? "" : `<label class="field"><span>Picker</span>
          <select id="nrx-assign">${(ui.pickers || PICKERS_FALLBACK).map((p) => `<option value="${esc(p.id)}" ${f.assign === p.id ? "selected" : ""}>${esc(p.name)}</option>`).join("")}</select>
        </label>`}
      </div>

      <h3>Medicines</h3>
      <div class="search-row">
        <div class="search-box">
          <label class="sr-only" for="nrx-search">Search medicines</label>
          <input id="nrx-search" data-bound value="${esc(f.search)}" placeholder="Type a medicine name, e.g. amox" autocomplete="off">
          ${results.length ? `<ul class="results">${results.map((d) => `<li><button data-act="nrx-add" data-id="${esc(d.drug_id)}">${esc(d.name)}${drugTags(d)}<span class="r-stock">${d.packs} in stock</span></button></li>`).join("")}</ul>` : ""}
        </div>
        ${dictateBtn("nrx", "Say the medicines")}
      </div>
      ${f.unresolved.length ? `<div class="unresolved">${f.unresolved.map((u, i) => `
        <div>Couldn't be sure about <q>${esc(u.text)}</q>.${u.candidates?.length ? ` Did you mean ${u.candidates.map((c) => `<button class="chip-btn" data-act="nrx-pick-cand" data-i="${i}" data-id="${esc(c.drug_id)}">${esc(c.name)}</button>`).join(" ")}?` : " Search for it above."}</div>`).join("")}</div>` : ""}

      ${
        f.lines.length
          ? `<ul class="form-lines">${f.lines.map((l, i) => `
            <li>
              <span class="fl-name">${esc(l.name)}${drugTags(l)}</span>
              ${stepper(`nrx-q-${i}`, l.qty, "packs")}
              <button class="link danger" data-act="nrx-del" data-i="${i}">Remove</button>
            </li>`).join("")}</ul>`
          : `<p class="hint">No medicines yet. Search above or tap <b>Say the medicines</b> and read them out, like <q>paracetamol 650 do strip, amoxicillin teen strip</q>.</p>`
      }
      ${f.err ? `<p class="error">${esc(f.err)}</p>` : ""}
      <div class="form-foot">
        <span class="hint">${f.lines.length} medicine${f.lines.length === 1 ? "" : "s"}. ${onPicker ? "The pharmacist checks the parchi at billing." : "It goes straight to the picker's phone."}</span>
        <button class="btn primary big" data-act="nrx-save" ${f.lines.length && f.name.trim() && !ui.busy.nrx ? "" : "disabled"}>${ui.busy.nrx || (onPicker ? "Create and open" : `Send to ${esc(pickerName(f.assign))}`)}</button>
      </div>
    </section>`;
}

function pickerName(id) {
  return ((ui.pickers || PICKERS_FALLBACK).find((p) => p.id === id) || {}).name || id;
}

function stepper(id, value, unit) {
  return `<span class="stepper">
    <button type="button" data-step="${id}" data-d="-1" aria-label="Less">−</button>
    <input id="${id}" data-bound type="number" min="1" max="500" value="${value}" inputmode="numeric" aria-label="Quantity in ${unit}">
    <button type="button" data-step="${id}" data-d="1" aria-label="More">+</button>
  </span>`;
}

// ---------- Counter: quick sale (loose tablets / OTC packs, no prescription) ----------

function saleState() {
  if (!ui.sale) ui.sale = { name: "", phone: "", lines: [], search: "", unresolved: [], done: null, err: "", key: newMid() };
  return ui.sale;
}

function salePrice(l) {
  const d = (ui.catalog || []).find((x) => x.drug_id === l.drug_id);
  if (!d) return 0;
  return (l.unit === "unit" ? d.mrp_per_unit_inr : d.mrp_inr) * l.qty;
}

function renderSale() {
  const f = saleState();
  if (f.done) {
    return `
      <section class="form-card done-card">
        <h2>Sale complete</h2>
        ${renderBill(f.done)}
        <div class="btn-row">
          <button class="btn primary" data-act="sale-again">New sale</button>
          <button class="btn ghost" data-act="counter-board">Back to the counter</button>
        </div>
      </section>`;
  }
  const results = searchCatalog(f.search);
  const total = f.lines.reduce((s, l) => s + salePrice(l), 0);
  return `
    <section class="form-card">
      <div class="form-head">
        <h2>Quick sale</h2>
        <button class="btn ghost small" data-act="counter-board">Cancel</button>
      </div>
      <p class="hint">For over-the-counter medicines sold without a prescription, as loose tablets or whole packs. Prices come from MRP, GST included. Schedule H and H1 medicines need a prescription.</p>
      <div class="field-grid two-col">
        <label class="field"><span>Customer <em>optional</em></span><input id="sale-name" data-bound value="${esc(f.name)}" placeholder="Walk-in customer" autocomplete="off"></label>
        <label class="field"><span>Phone <em>optional</em></span><input id="sale-phone" data-bound value="${esc(f.phone)}" inputmode="tel" autocomplete="off"></label>
      </div>
      <div class="search-row">
        <div class="search-box">
          <label class="sr-only" for="sale-search">Search medicines</label>
          <input id="sale-search" data-bound value="${esc(f.search)}" placeholder="Type a medicine name, e.g. para" autocomplete="off">
          ${results.length ? `<ul class="results">${results.map((d) => d.needs_rx
            ? `<li><span class="result-off">${esc(d.name)}${drugTags(d)}<span class="r-stock">Needs a prescription</span></span></li>`
            : `<li><button data-act="sale-add" data-id="${esc(d.drug_id)}">${esc(d.name)}<span class="r-stock">${inr(d.mrp_inr)} per pack${d.units_per_pack > 1 ? `, ${inr(d.mrp_per_unit_inr)} each` : ""}</span></button></li>`).join("")}</ul>` : ""}
        </div>
        ${dictateBtn("sale", "Say the items")}
      </div>
      ${f.unresolved.length ? `<div class="unresolved">${f.unresolved.map((u) => `<div>${esc(u.msg)}</div>`).join("")}</div>` : ""}
      ${
        f.lines.length
          ? `<ul class="form-lines">${f.lines.map((l, i) => {
              const d = (ui.catalog || []).find((x) => x.drug_id === l.drug_id) || {};
              return `
            <li>
              <span class="fl-name">${esc(l.name)}<span class="muted small"> ${d.units_per_pack > 1 ? `${d.total_units} tablets in stock` : `${d.packs} in stock`}</span></span>
              ${stepper(`sale-q-${i}`, l.qty, l.unit === "unit" ? "tablets" : "packs")}
              ${d.units_per_pack > 1 ? `<span class="seg" role="group" aria-label="Sell as">
                  <button class="${l.unit === "unit" ? "on" : ""}" data-act="sale-unit" data-i="${i}" data-u="unit">Tablets</button>
                  <button class="${l.unit === "pack" ? "on" : ""}" data-act="sale-unit" data-i="${i}" data-u="pack">Strips</button>
                </span>` : `<span class="seg-fill"></span>`}
              <span class="fl-amt">${inr(salePrice(l))}</span>
              <button class="link danger" data-act="sale-del" data-i="${i}">Remove</button>
            </li>`;
            }).join("")}</ul>`
          : `<p class="hint">Nothing added. Search, or tap <b>Say the items</b> and say something like <q>4 goli paracetamol, ORS do sachet</q>.</p>`
      }
      ${f.err ? `<p class="error">${esc(f.err)}</p>` : ""}
      <div class="form-foot">
        <span class="sale-total">Total <b>${inr(total)}</b></span>
        <button class="btn primary big" data-act="sale-save" ${f.lines.length ? "" : "disabled"}>Complete sale</button>
      </div>
    </section>`;
}

// ---------- Store (owner): stock, bills, day's sales, expiry ----------

function renderStore() {
  if (!ui.counterToken || ui.counterError) return renderLogin("Store sign-in");
  const st = storeState();
  const sections = [["stock", "Stock"], ["bills", "Bills"], ["day", "Day's sales"], ["expiry", "Expiry"]];
  if (!st.loaded?.[st.section]) storeLoad(st.section);
  return `
    <nav class="subnav no-print" aria-label="Store sections">
      ${sections.map(([k, l]) => `<button class="sub-btn ${st.section === k ? "on" : ""}" data-store="${k}">${l}</button>`).join("")}
    </nav>
    ${st.section === "stock" ? renderStock(st) : ""}
    ${st.section === "bills" ? renderBills(st) : ""}
    ${st.section === "day" ? renderDay(st) : ""}
    ${st.section === "expiry" ? renderExpiry(st) : ""}
  `;
}

let storeTimer = null;
let storeFirstAsk = 0;
function storeRefreshSoon() {
  // Live: every stock or bill change on the counter socket refreshes the open store section.
  // Debounced, but never postponed more than 1.5 s by a steady stream of updates.
  clearTimeout(storeTimer);
  if (!storeFirstAsk) storeFirstAsk = Date.now();
  const wait = Math.max(0, Math.min(250, 1500 - (Date.now() - storeFirstAsk)));
  storeTimer = setTimeout(() => {
    storeFirstAsk = 0;
    ui.catalog = null;
    if (ui.tab === "store") storeLoad(storeState().section);
    if (ui.tab === "counter" && (ui.counterMode === "sale" || ui.counterMode === "new_rx")) loadCatalog(true).then(render).catch(() => {});
  }, 250);
}

async function storeLoad(section) {
  const st = storeState();
  st.loaded = st.loaded || {};
  st.loaded[section] = true;
  try {
    if (section === "stock") {
      await loadCatalog(true);
      st.stock = ui.catalog;
    } else if (section === "bills") {
      const p = new URLSearchParams({ q: st.billQ, date_from: st.billFrom, date_to: st.billTo, kind: st.billKind, returns_only: st.billReturns ? "true" : "false" });
      st.bills = (await api(`/api/store/bills?${p}`)).bills;
      if (st.billSel) st.billDetail = await api(`/api/store/bills/${encodeURIComponent(st.billSel)}`);
    } else if (section === "day") {
      st.day = await api(`/api/store/day-report?day=${encodeURIComponent(st.dayDate)}`);
    } else if (section === "expiry") {
      st.expiry = await api(`/api/store/expiry?days=${st.expDays}`);
    }
    st.formErr = "";
  } catch (e) {
    st.formErr = e.message;
  }
  render();
}

function stockLine(d) {
  if (d.units_per_pack > 1) {
    return `<b>${d.packs}</b> strip${d.packs === 1 ? "" : "s"}${d.loose_units ? ` + ${d.loose_units} loose` : ""}<div class="muted small">${d.total_units} ${d.form}s</div>`;
  }
  return `<b>${d.packs}</b> ${esc(d.form || "pack")}${d.packs === 1 ? "" : "s"}`;
}

function renderStock(st) {
  const q = st.stockQ.toLowerCase().split(/\s+/).filter(Boolean);
  const rows = (st.stock || []).filter((d) => {
    const hay = `${d.name} ${d.generic || ""} ${d.drug_id} ${d.racks.join(" ")}`.toLowerCase();
    return q.every((w) => hay.includes(w));
  });
  const low = (st.stock || []).filter((d) => d.low).length;
  return `
    <section class="panel">
      <div class="panel-head">
        <div class="search-row grow">
          <div class="search-box grow">
            <label class="sr-only" for="stock-search">Search stock</label>
            <input id="stock-search" data-bound class="big-search" value="${esc(st.stockQ)}" placeholder="Search by medicine, generic name or rack" autocomplete="off">
          </div>
          ${dictateBtn("stock", "Say it")}
        </div>
        <div class="btn-row">
          <button class="btn primary" data-act="form-receive">Receive stock</button>
          <button class="btn ghost" data-act="form-medicine">Add new medicine</button>
        </div>
      </div>
      ${st.form ? renderStockForm(st) : ""}
      <p class="hint">${rows.length} of ${(st.stock || []).length} medicines${low ? `. <b>${low}</b> running low.` : "."} Updates live as medicines are picked, sold, returned or received.</p>
      <table class="items stock cards">
        <thead><tr><th scope="col">Medicine</th><th scope="col">In stock</th><th scope="col">Rack</th><th scope="col">Next expiry</th><th scope="col" class="num">MRP</th></tr></thead>
        <tbody>
          ${rows.map((d) => `
            <tr class="clickable ${d.low ? "low" : ""}" data-expand="${esc(d.drug_id)}" tabindex="0" aria-expanded="${!!st.expanded[d.drug_id]}">
              <td class="c-full"><b>${esc(d.name)}</b>${drugTags(d)}<div class="muted small"><span class="code">${esc(d.drug_id)}</span> ${esc(d.pack)}</div></td>
              <td data-label="In stock">${stockLine(d)}${d.low ? `<div class="low-note">Running low</div>` : ""}${d.expired_packs ? `<div class="exp-note">${d.expired_packs} expired, not counted</div>` : ""}</td>
              <td data-label="Rack">${esc(d.racks.join(", "))}</td>
              <td data-label="Next expiry">${d.nearest_expiry_label ? `${esc(d.nearest_expiry_label)}${d.nearest_days <= 60 ? `<div class="exp-note">${d.nearest_days} days left</div>` : ""}` : "<span class=muted>None in stock</span>"}</td>
              <td class="num" data-label="MRP">${inr(d.mrp_inr)}${d.units_per_pack > 1 ? `<div class="muted small">${inr(d.mrp_per_unit_inr)} each</div>` : ""}</td>
            </tr>
            ${st.expanded[d.drug_id] ? `
            <tr class="sub"><td colspan="5" class="c-full">
              <table class="batches"><thead><tr><th>Batch</th><th>Expiry</th><th>Rack</th><th class="num">Packs</th><th class="num">Loose</th></tr></thead>
              <tbody>${d.batches.map((b) => `<tr class="${b.expired ? "expired" : ""}"><td><span class="code">${esc(b.batch_id)}</span></td><td>${esc(b.expiry_label)}${b.expired ? " <span class=\"mini bad\">Expired</span>" : b.days_to_expiry <= 60 ? ` <span class="mini held">${b.days_to_expiry} days</span>` : ""}</td><td>${esc(b.rack)}</td><td class="num">${b.on_hand}</td><td class="num">${b.loose_units || 0}</td></tr>`).join("")}</tbody></table>
            </td></tr>` : ""}`).join("")}
        </tbody>
      </table>
      ${rows.length === 0 && st.stock ? `<p class="hint">Nothing matches <q>${esc(st.stockQ)}</q>. Check the spelling, or add it as a new medicine.</p>` : ""}
    </section>`;
}

function renderStockForm(st) {
  const f = st.form;
  if (f.type === "receive") {
    return `
      <form class="inline-form" id="form-receive">
        <h3>Receive stock</h3>
        <div class="field-grid">
          <label class="field"><span>Medicine</span><select id="rcv-drug">${(st.stock || []).map((d) => `<option value="${esc(d.drug_id)}" ${f.drug_id === d.drug_id ? "selected" : ""}>${esc(d.name)}</option>`).join("")}</select></label>
          <label class="field"><span>Packs received</span><input id="rcv-qty" type="number" min="1" value="10" inputmode="numeric"></label>
          <label class="field"><span>Expiry month</span><input id="rcv-exp" type="month" required></label>
          <label class="field"><span>Batch no. <em>optional</em></span><input id="rcv-batch" placeholder="From the strip" autocomplete="off"></label>
          <label class="field"><span>Rack <em>optional</em></span><input id="rcv-rack" placeholder="e.g. A2" autocomplete="off"></label>
        </div>
        ${st.formErr ? `<p class="error">${esc(st.formErr)}</p>` : ""}
        <div class="btn-row"><button class="btn primary" type="submit">Add to stock</button><button class="btn ghost" type="button" data-act="form-close">Cancel</button></div>
      </form>`;
  }
  return `
    <form class="inline-form" id="form-medicine">
      <h3>Add a new medicine</h3>
      <div class="field-grid">
        <label class="field"><span>Name on the pack</span><input id="med-name" placeholder="e.g. Cetirizine 10 mg tablet" required autocomplete="off"></label>
        <label class="field"><span>Generic name</span><input id="med-generic" placeholder="e.g. cetirizine" required autocomplete="off"></label>
        <label class="field"><span>Strength</span><input id="med-strength" placeholder="e.g. 10 mg" autocomplete="off"></label>
        <label class="field"><span>Form</span><select id="med-form"><option>tablet</option><option>capsule</option><option>syrup</option><option>sachet</option><option>injection</option><option>pen</option><option>cream</option></select></label>
        <label class="field"><span>Tablets per strip</span><input id="med-units" type="number" min="1" value="10" inputmode="numeric"></label>
        <label class="field"><span>Schedule</span><select id="med-schedule"><option value="OTC">Over the counter</option><option value="H">Schedule H (prescription)</option><option value="H1">Schedule H1 (prescription + register)</option></select></label>
        <label class="field"><span>MRP per pack (₹)</span><input id="med-mrp" type="number" min="0.5" step="0.01" required inputmode="decimal"></label>
        <label class="field"><span>GST</span><select id="med-gst"><option>12</option><option>5</option><option>18</option><option>0</option><option>28</option></select></label>
      </div>
      <label class="check"><input type="checkbox" id="med-cold"> Keep cold (fridge)</label>
      ${st.formErr ? `<p class="error">${esc(st.formErr)}</p>` : ""}
      <div class="btn-row"><button class="btn primary" type="submit">Add medicine</button><button class="btn ghost" type="button" data-act="form-close">Cancel</button></div>
    </form>`;
}

function renderBills(st) {
  if (isPhone() && st.billDetail) {
    return `<button class="back-link" data-act="bill-close">All bills</button>${renderBillDetail(st)}`;
  }
  const list = st.bills || [];
  const total = list.reduce((s, b) => s + b.total_inr - b.refund_inr, 0);
  return `
    <div class="bills-layout ${st.billDetail ? "with-detail" : ""}">
      <section class="panel">
        ${isPhone() ? `<button class="btn ghost small filter-toggle" data-act="toggle-filters" aria-expanded="${!!st.filtersOpen}">${st.filtersOpen ? "Hide filters" : "Filters"}${st.billFrom || st.billTo || st.billKind || st.billReturns ? " (on)" : ""}</button>` : ""}
        <form class="filters ${isPhone() && !st.filtersOpen ? "collapsed" : ""}" id="bill-filters">
          <label class="field grow"><span>Search</span><input id="bill-q" data-bound value="${esc(st.billQ)}" placeholder="Customer, phone, bill or Rx no., medicine" autocomplete="off"></label>
          <label class="field"><span>From</span><input id="bill-from" type="date" value="${esc(st.billFrom)}"></label>
          <label class="field"><span>To</span><input id="bill-to" type="date" value="${esc(st.billTo)}"></label>
          <label class="field"><span>Type</span><select id="bill-kind">
            <option value="" ${st.billKind === "" ? "selected" : ""}>All</option>
            <option value="RX" ${st.billKind === "RX" ? "selected" : ""}>Prescription</option>
            <option value="COUNTER" ${st.billKind === "COUNTER" ? "selected" : ""}>Quick sale</option>
          </select></label>
          <label class="check"><input type="checkbox" id="bill-returns" ${st.billReturns ? "checked" : ""}> With returns</label>
          <button class="btn primary" type="submit">Search</button>
          ${st.billQ || st.billFrom || st.billTo || st.billKind || st.billReturns ? `<button class="btn ghost" type="button" data-act="bill-clear">Clear</button>` : ""}
        </form>
        <p class="hint">${list.length} bill${list.length === 1 ? "" : "s"}, ${inr(total)} after returns.</p>
        <table class="items cards bills-table">
          <thead><tr><th scope="col">Bill</th><th scope="col">Date</th><th scope="col">Customer</th><th scope="col">Picked / sold by</th><th scope="col">Type</th><th scope="col" class="num">Total</th></tr></thead>
          <tbody>
            ${list.map((b) => `
              <tr class="clickable ${st.billSel === b.bill_id ? "on" : ""}" data-bill="${esc(b.bill_id)}" tabindex="0">
                <td class="c-bill"><span class="code">${esc(b.bill_id)}</span>${b.demo ? ` <span class="mini">Sample</span>` : ""}</td>
                <td class="c-date">${esc(fmtTime(b.created_at))}</td>
                <td class="c-cust">${esc(b.patient_label || "")}${b.patient_phone ? `<div class="muted small">${esc(b.patient_phone)}</div>` : ""}</td>
                <td class="c-staff">${esc(billStaff(b))}</td>
                <td class="c-type">${b.kind === "COUNTER" ? "Quick sale" : `Prescription${b.rx_id ? `<div class="muted small">${esc(b.rx_id)}</div>` : ""}`}</td>
                <td class="num c-total">${inr(b.total_inr)}${b.refund_inr ? `<div class="refund">−${inr(b.refund_inr)} returned</div>` : ""}</td>
              </tr>`).join("")}
          </tbody>
        </table>
        ${list.length === 0 && st.bills ? `<p class="hint">No bills match. Try a wider date range or clear the search.</p>` : ""}
      </section>
      ${st.billDetail ? renderBillDetail(st) : ""}
    </div>`;
}

function renderBillDetail(st) {
  const b = st.billDetail;
  const canReturn = !b.demo && b.lines.some((l) => l.qty > l.returned);
  return `
    <aside class="panel bill-detail">
      <div class="panel-head">
        <div>
          <h2>${esc(b.patient_label || "Customer")}</h2>
          <div class="rx-meta">${b.kind === "COUNTER" ? "Quick sale" : `Prescription <span class="code">${esc(b.rx_id || "")}</span>${b.prescriber ? `, ${esc(b.prescriber)}` : ""}`}. ${esc(fmtTime(b.created_at))}${b.patient_phone ? `. ${esc(b.patient_phone)}` : ""}</div>
        </div>
        <button class="btn ghost small hide-phone" data-act="bill-close">Close</button>
      </div>
      ${renderBill(b)}
      ${(b.declined || []).length ? `<p class="hint">Customer didn't want: ${b.declined.map((d) => esc(d.name)).join(", ")}</p>` : ""}
      ${b.returns.length ? `
        <h3>Returns</h3>
        <ul class="ret-list">${b.returns.map((r) => `<li><span class="code">${esc(r.return_id)}</span> ${esc(fmtTime(r.created_at))}: ${r.items.map((i) => `${esc(i.drug_name)} × ${i.qty}${i.unit === "unit" ? " tablets" : ""}`).join(", ")}. Refund <b>${inr(r.refund_inr)}</b>. <span class="muted">${esc(r.reason)}</span></li>`).join("")}</ul>` : ""}
      ${canReturn ? `
        <form class="inline-form" id="form-return">
          <h3>Return items</h3>
          <p class="hint">Returned items go back into the same batch on the shelf.</p>
          ${b.lines.map((l) => l.qty > l.returned ? `
            <div class="ret-row">
              <span>${esc(l.drug_name)} <span class="muted small">bought ${l.qty}${l.unit === "unit" ? " tablets" : ""}${l.returned ? `, ${l.returned} already back` : ""}</span></span>
              <input type="number" id="ret-${l.line_index}" data-bound min="0" max="${l.qty - l.returned}" value="${st.retQty[l.line_index] ?? 0}" inputmode="numeric" aria-label="Quantity returned">
            </div>` : "").join("")}
          <label class="field"><span>Reason <em>optional</em></span><input id="ret-reason" data-bound value="${esc(st.retReason)}" placeholder="e.g. doctor changed the dose" autocomplete="off"></label>
          ${st.formErr ? `<p class="error">${esc(st.formErr)}</p>` : ""}
          <button class="btn primary" type="submit">Process return and refund</button>
        </form>` : b.demo ? `<p class="hint">Sample bill from the demo history. Returns work on real bills.</p>` : ""}
    </aside>`;
}

function renderDay(st) {
  const r = st.day;
  return `
    <section class="panel day">
      <div class="panel-head">
        <div>
          <h2>Sales for ${esc(fmtDay(st.dayDate))}</h2>
          <p class="hint">Every bill, return and expiry write-off for the day.</p>
        </div>
        <div class="btn-row no-print">
          <label class="field inline"><span class="sr-only">Day</span><input id="day-date" type="date" value="${esc(st.dayDate)}" max="${todayLocal()}"></label>
          <button class="btn ghost" data-act="day-print">Print</button>
        </div>
      </div>
      ${!r ? `<p class="hint">Loading…</p>` : `
      <section class="stats">
        ${stat("Bills", r.bills_count, `${r.rx_bills} prescription, ${r.counter_sales} quick sale`)}
        ${stat("Sales", inr(r.gross_inr), `Includes ${inr(r.gst_inr)} GST`)}
        ${stat("Returns", inr(r.refunds_inr), `${r.returns.length} refund${r.returns.length === 1 ? "" : "s"}`)}
        ${stat("Net", inr(r.net_inr), "Sales minus refunds")}
      </section>
      <div class="two">
        <div>
          <h3>Medicines sold</h3>
          ${r.sold.length ? `<table class="items"><thead><tr><th scope="col">Medicine</th><th scope="col" class="num">Qty</th><th scope="col" class="num">Amount</th></tr></thead><tbody>
            ${r.sold.map((s) => `<tr><td>${esc(s.name)}</td><td class="num">${s.qty}${s.unit === "unit" ? " tabs" : ""}</td><td class="num">${inr(s.amount_inr)}</td></tr>`).join("")}</tbody></table>` : `<p class="hint">Nothing sold.</p>`}
        </div>
        <div>
          <h3>Returned by customers</h3>
          ${r.returned.length ? `<table class="items"><thead><tr><th scope="col">Medicine</th><th scope="col" class="num">Qty</th><th scope="col" class="num">Refund</th></tr></thead><tbody>
            ${r.returned.map((s) => `<tr><td>${esc(s.name)}</td><td class="num">${s.qty}${s.unit === "unit" ? " tabs" : ""}</td><td class="num">${inr(s.refund_inr)}</td></tr>`).join("")}</tbody></table>` : `<p class="hint">No returns.</p>`}
          <h3 class="mt">Sent back to the supplier</h3>
          ${r.supplier_returns.length ? `<ul class="ret-list">${r.supplier_returns.map((s) => `<li>${esc(s.name)}, batch <span class="code">${esc(s.batch_id)}</span> (${esc(s.expiry_label)}): ${s.packs} pack${s.packs === 1 ? "" : "s"}, ${inr(s.value_inr)}</li>`).join("")}</ul>` : `<p class="hint">None.</p>`}
        </div>
      </div>
      <h3 class="mt">Bills</h3>
      ${r.bills.length ? `<table class="items"><thead><tr><th scope="col">Bill</th><th scope="col">Time</th><th scope="col">Customer</th><th scope="col">Picked / sold by</th><th scope="col">Type</th><th scope="col" class="num">Total</th></tr></thead><tbody>
        ${r.bills.map((b) => `<tr><td><span class="code">${esc(b.bill_id)}</span></td><td>${esc(new Date(b.created_at * 1000).toLocaleTimeString("en-IN", { hour: "numeric", minute: "2-digit" }))}</td><td>${esc(b.patient_label || "")}</td><td>${esc(billStaff(b))}</td><td>${b.kind === "COUNTER" ? "Quick sale" : "Prescription"}</td><td class="num">${inr(b.total_inr)}${b.refund_inr ? `<div class="refund">−${inr(b.refund_inr)}</div>` : ""}</td></tr>`).join("")}</tbody></table>` : `<p class="hint">No bills on this day.</p>`}`}
    </section>`;
}

function renderExpiry(st) {
  const e = st.expiry;
  const items = e?.items || [];
  const value = items.reduce((s, x) => s + x.value_inr, 0);
  return `
    <section class="panel">
      <div class="panel-head">
        <div>
          <h2>Expired and expiring soon</h2>
          <p class="hint">Batches past expiry or expiring within the window. Expired stock can never be picked or sold. Send it back to the supplier to take it off the shelf count.</p>
        </div>
        <span class="seg" role="group" aria-label="Window">
          ${[30, 60, 90].map((d) => `<button class="${st.expDays === d ? "on" : ""}" data-act="exp-days" data-d="${d}">${d} days</button>`).join("")}
        </span>
      </div>
      ${!e ? `<p class="hint">Loading…</p>` : items.length === 0 ? `<p class="ok-note">Nothing expires in the next ${st.expDays} days.</p>` : `
      <p class="hint">${items.length} batch${items.length === 1 ? "" : "es"}, ${inr(value)} at MRP.</p>
      <table class="items cards">
        <thead><tr><th scope="col">Medicine</th><th scope="col">Batch and rack</th><th scope="col">Expiry</th><th scope="col" class="num">Quantity</th><th scope="col" class="num">Value</th><th scope="col"><span class="sr-only">Action</span></th></tr></thead>
        <tbody>${items.map((x) => `
          <tr class="${x.expired ? "expired" : ""}">
            <td class="c-full"><b>${esc(x.name)}</b></td>
            <td data-label="Batch"><span class="code">${esc(x.batch_id)}</span><div class="muted small">${esc(x.rack || "")}</div></td>
            <td data-label="Expiry">${esc(x.expiry_label)}<div>${x.expired ? `<span class="mini bad">Expired ${-x.days_to_expiry} days ago</span>` : `<span class="mini held">${x.days_to_expiry} days left</span>`}</div></td>
            <td class="num" data-label="Quantity">${x.on_hand}${x.loose_units ? ` + ${x.loose_units} loose` : ""}</td>
            <td class="num" data-label="Value">${inr(x.value_inr)}</td>
            <td class="num c-full">${st.confirmSR === x.batch_id
              ? `<span class="confirm-inline">Take all of it off the shelf? <button class="btn danger-ghost small" data-act="sr-yes" data-b="${esc(x.batch_id)}">Yes, send back</button> <button class="link" data-act="sr-no">Keep</button></span>`
              : `<button class="btn ghost small" data-act="sr-ask" data-b="${esc(x.batch_id)}">Send back to supplier</button>`}</td>
          </tr>`).join("")}</tbody>
      </table>`}
      ${(e?.supplier_returns || []).length ? `
        <h3 class="mt">Sent back recently</h3>
        <ul class="ret-list">${e.supplier_returns.map((s) => `<li><span class="code">${esc(s.id)}</span> ${esc(fmtTime(s.created_at))}: ${esc(s.name)}, batch <span class="code">${esc(s.batch_id)}</span>, ${s.packs} pack${s.packs === 1 ? "" : "s"}${s.loose_units ? ` + ${s.loose_units} loose` : ""}, ${inr(s.value_inr)}</li>`).join("")}</ul>` : ""}
    </section>`;
}

// ---------- Event wiring for store + counter forms ----------

function num(id, fallback = 1) {
  const el = document.getElementById(id);
  const v = el ? parseInt(el.value, 10) : NaN;
  return Number.isFinite(v) ? v : fallback;
}

function addItems(target, items) {
  // target: ui.newRx or ui.sale; items from /parse-items
  target.unresolved = [];
  for (const it of items) {
    if (it.status === "RESOLVED") {
      const d = (ui.catalog || []).find((x) => x.drug_id === it.drug_id);
      if (target === ui.sale && d?.needs_rx) {
        target.unresolved.push({ msg: `${it.name} needs a prescription, so it can't be a quick sale.` });
        continue;
      }
      const existing = target.lines.find((l) => l.drug_id === it.drug_id);
      if (existing) existing.qty = it.qty;
      else target.lines.push({ drug_id: it.drug_id, name: it.name, qty: it.qty, unit: target === ui.sale && d?.units_per_pack > 1 ? it.unit : "pack",
                               schedule: d?.schedule, cold_chain: d?.cold_chain, lasa_group: d?.lasa_group });
    } else {
      target.unresolved.push({ text: it.text, candidates: it.candidates || [], msg: `Couldn't find "${it.text}". Search for it instead.` });
    }
  }
}

function addFromCatalog(target, drugId) {
  const d = (ui.catalog || []).find((x) => x.drug_id === drugId);
  if (!d || target.lines.some((l) => l.drug_id === drugId)) { target.search = ""; return; }
  target.lines.push({ drug_id: d.drug_id, name: d.name, qty: 1, unit: target === ui.sale && d.units_per_pack > 1 ? "unit" : "pack",
                      schedule: d.schedule, cold_chain: d.cold_chain, lasa_group: d.lasa_group });
  target.search = "";
}

function syncLineQty(target, prefix) {
  target.lines.forEach((l, i) => { l.qty = Math.max(1, Math.min(500, num(`${prefix}-${i}`, l.qty))); });
}

// --- Owner's voice assistant (Counter only, behind the counter token) ---
// A separate Gemini Live session with read-only owner tools: sales, who picked and sold what, bills, stock, expiry,
// pending work. The picker's phone never opens it (no counter token) and its own agent refuses these questions.
const owner = { open: false, state: "off", reason: "", lines: [], ws: null, micStream: null, micCtx: null, node: null, tool: "" };
const OWNER_TOOL_LABEL = { sales_summary: "Checking sales", staff_activity: "Checking staff work", find_bills: "Finding bills",
  bill_details: "Opening the bill", stock_lookup: "Checking stock", store_overview: "Checking the whole store", expiring_soon: "Checking expiry", open_work: "Checking pending work" };
const OWNER_HINTS = ["Aaj ki sale kitni hui?", "Ramesh ne aaj kya pick kiya?", "Is hafte ki sale?", "Insulin kitna bacha hai?",
  "Kya expire hone wala hai?", "Abhi kya pending hai?"];

function renderOwnerPanel() {
  const st = { connecting: "Connecting…", live: owner.tool ? `${OWNER_TOOL_LABEL[owner.tool] || "Checking"}…` : "Listening. Ask anything about the shop.",
               text_only: `Voice is off: ${owner.reason}. Type your question.`, off: owner.reason || "Closed." }[owner.state] || "";
  return `
    <section class="owner-panel" aria-label="Ask about the shop">
      <div class="owner-top">
        <span class="owner-dot ${owner.state}" aria-hidden="true"></span>
        <span class="owner-state" role="status">${esc(st)}</span>
        ${owner.state === "off" ? `<button class="btn ghost small" data-act="owner-toggle">Start again</button>` : ""}
      </div>
      <div class="owner-chat chat" aria-live="polite">
        ${owner.lines.length ? owner.lines.map((l) => `<p class="owner-line ${l.role}"><b>${l.role === "owner" ? "You" : "Shiftmate"}</b> ${esc(l.text)}</p>`).join("")
          : `<p class="muted">Only the owner sees this. Answers come from the shop's records; nothing is changed from here.</p>`}
      </div>
      <form class="owner-ask" id="owner-form">
        <label class="sr-only" for="owner-q">Type a question</label>
        <input type="text" id="owner-q" placeholder="Or type: aaj ki sale kitni hui?" autocomplete="off">
        <button type="submit" class="btn primary">Ask</button>
      </form>
      <div class="owner-hints">${OWNER_HINTS.map((h) => `<button class="chip" data-act="owner-hint" data-q="${esc(h)}">${esc(h)}</button>`).join("")}</div>
    </section>`;
}

function ownerLine(role, text, final = false) {
  const last = owner.lines[owner.lines.length - 1];
  if (last && last.role === role && !last.final) last.text += text;
  else owner.lines.push({ role, text, final });
  if (final && owner.lines.length) owner.lines[owner.lines.length - 1].final = true;
  if (owner.lines.length > 40) owner.lines.splice(0, owner.lines.length - 40);
}

function ownerOnMessage(m) {
  if (m.type === "owner_status") {
    owner.state = m.state === "closed" ? "off" : m.state;
    owner.reason = m.reason || "";
    if (m.state === "live") ownerStartMic();
    if (m.state === "closed") { ownerStopMic(); flushPlaybackBuffer(); }
  } else if (m.type === "owner_transcript") {
    if (m.role === "assistant") owner.tool = "";
    ownerLine(m.role, m.text, !!m.final);
  } else if (m.type === "owner_audio") {
    owner.tool = "";
    enqueuePcm24k(m.pcm_b64, m.sample_rate || 24000);
    return;
  } else if (m.type === "owner_interrupted") {
    flushPlaybackBuffer();
  } else if (m.type === "owner_turn_done") {
    owner.lines.forEach((l) => { l.final = true; });
    owner.tool = "";
  } else if (m.type === "owner_tool") {
    owner.tool = m.name;
  }
  if (ui.tab === "counter") { render(); requestAnimationFrame(() => { const c = document.querySelector(".owner-chat"); if (c) c.scrollTop = c.scrollHeight; }); }
}

function ownerStart() {
  if (owner.ws) return;
  if (ui.micActive) stopMic();                       // one microphone at a time on this device
  owner.open = true; owner.state = "connecting"; owner.reason = ""; owner.tool = "";
  ensureAudioContext();
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws-owner?token=${encodeURIComponent(ui.counterToken)}`);
  owner.ws = ws;
  ws.onmessage = (ev) => { try { ownerOnMessage(JSON.parse(ev.data)); } catch (_) {} };
  ws.onclose = (ev) => {
    if (owner.ws !== ws) return;
    owner.ws = null;
    ownerStopMic();
    if (owner.open && owner.state !== "off") { owner.state = "off"; owner.reason = ev.code === 4401 ? "Sign in to the counter again." : "Closed."; }
    render();
  };
  render();
}

function ownerStop() {
  owner.open = false; owner.state = "off";
  try { owner.ws && owner.ws.send(JSON.stringify({ type: "stop" })); } catch (_) {}
  try { owner.ws && owner.ws.close(); } catch (_) {}
  owner.ws = null;
  ownerStopMic();
  flushPlaybackBuffer();
  render();
}

async function ownerStartMic() {
  if (owner.micStream) return;
  try {
    owner.micStream = await navigator.mediaDevices.getUserMedia({
      audio: { sampleRate: 16000, channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true }
    });
    owner.micCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 16000 });
    const src = owner.micCtx.createMediaStreamSource(owner.micStream);
    if (owner.micCtx.audioWorklet) {
      await owner.micCtx.audioWorklet.addModule("/static/pcm-worklet.js");
      owner.node = new AudioWorkletNode(owner.micCtx, "pcm-capture");
      owner.node.port.onmessage = (e) => ownerSendFrame(e.data);
    } else {
      owner.node = owner.micCtx.createScriptProcessor(2048, 1, 1);
      owner.node.onaudioprocess = (e) => ownerSendFrame(new Float32Array(e.inputBuffer.getChannelData(0)));
      owner.node.connect(owner.micCtx.destination);
    }
    src.connect(owner.node);
  } catch (err) {
    owner.state = "text_only"; owner.reason = "microphone not allowed";
    render();
  }
}

function ownerStopMic() {
  try { owner.micStream && owner.micStream.getTracks().forEach((t) => t.stop()); } catch (_) {}
  try { owner.micCtx && owner.micCtx.close(); } catch (_) {}
  owner.micStream = null; owner.micCtx = null; owner.node = null;
}

function ownerSendFrame(input) {
  if (!owner.ws || owner.ws.readyState !== WebSocket.OPEN) return;
  const pcm16 = new Int16Array(input.length);
  for (let i = 0; i < input.length; i++) {
    const c = Math.max(-1, Math.min(1, input[i]));
    pcm16[i] = c < 0 ? c * 0x8000 : c * 0x7fff;
  }
  const bytes = new Uint8Array(pcm16.buffer);
  let bin = "";
  for (let i = 0; i < bytes.byteLength; i++) bin += String.fromCharCode(bytes[i]);
  owner.ws.send(JSON.stringify({ type: "audio", pcm_b64: btoa(bin) }));
}

function ownerAsk(text) {
  const q = (text || "").trim();
  if (!q || !owner.ws || owner.ws.readyState !== WebSocket.OPEN) return;
  owner.lines.forEach((l) => { l.final = true; });
  ownerLine("owner", q, true);
  owner.ws.send(JSON.stringify({ type: "text", text: q }));
  render();
}

function bindOwnerEvents() {
  const f = document.getElementById("owner-form");
  if (f) f.onsubmit = (e) => {
    e.preventDefault();
    const inp = document.getElementById("owner-q");
    const q = inp ? inp.value : "";
    if (inp) inp.value = "";
    ownerAsk(q);
  };
}

const ACTIONS = {
  "owner-toggle": () => { if (owner.open && owner.state !== "off") ownerStop(); else { owner.ws = null; ownerStart(); } },
  "owner-hint": (el) => ownerAsk(el.dataset.q),
  "counter-board": () => { ui.counterMode = "board"; render(); },
  "open-new-rx": async () => { ui.counterMode = "new_rx"; ui.newRx = null; render(); await loadCatalog().catch(() => {}); render(); },
  "open-sale": async () => { ui.counterMode = "sale"; ui.sale = null; render(); await loadCatalog().catch(() => {}); render(); },
  "newrx-again": () => { ui.newRx = null; render(); },
  "nrx-add": (el) => { addFromCatalog(newRxState(), el.dataset.id); renderNow(); document.getElementById("nrx-search")?.focus(); },
  "nrx-del": (el) => { const f = newRxState(); syncLineQty(f, "nrx-q"); f.lines.splice(+el.dataset.i, 1); render(); },
  "nrx-pick-cand": (el) => { const f = newRxState(); addFromCatalog(f, el.dataset.id); f.unresolved.splice(+el.dataset.i, 1); render(); },
  "nrx-save": async (el) => {
    const f = newRxState();
    syncLineQty(f, "nrx-q");
    const body = { patient_label: f.name, phone: f.phone, prescriber: f.doctor, lines: f.lines.map((l) => ({ drug_id: l.drug_id, qty: l.qty })) };
    ui.busy.nrx = "Creating…";
    renderNow();
    try {
      if (nrxOnPicker()) {
        await pickerApi("rx", body);        // assigned to this picker; the server opens it and the state push redraws
        ui.newRxPicker = null;
        ui.pickerNewRx = false;
      } else {
        f.done = await api("/api/counter/rx", { ...body, assign_to: f.assign });
        f.err = "";
        ui.selectedRx = f.done.rx_id;
      }
    } catch (e) { f.err = e.message; }
    delete ui.busy.nrx;
    render();
  },
  "picker-new-rx": async () => { ui.pickerNewRx = true; ui.newRxPicker = null; render(); await loadFormCatalog().catch(() => {}); render(); },
  "picker-new-rx-close": () => { ui.pickerNewRx = false; ui.newRxPicker = null; render(); },
  "nrx-voice-cancel": () => { sendWs({ type: "ui_new_rx_cancel" }); },
  "sale-again": () => { ui.sale = null; render(); },
  "sale-add": (el) => { addFromCatalog(saleState(), el.dataset.id); renderNow(); document.getElementById("sale-search")?.focus(); },
  "sale-del": (el) => { const f = saleState(); syncLineQty(f, "sale-q"); f.lines.splice(+el.dataset.i, 1); render(); },
  "sale-unit": (el) => { const f = saleState(); syncLineQty(f, "sale-q"); f.lines[+el.dataset.i].unit = el.dataset.u; render(); },
  "sale-save": async (el) => {
    const f = saleState();
    syncLineQty(f, "sale-q");
    el.disabled = true;
    try {
      f.done = await api("/api/counter/sale", { customer: f.name, phone: f.phone, idempotency_key: f.key,
                                                items: f.lines.map((l) => ({ drug_id: l.drug_id, qty: l.qty, unit: l.unit })) });
      f.err = "";
    } catch (e) { f.err = e.message; }
    render();
  },
  "rm-ask": (el) => { ui.confirmRemove = `${el.dataset.rx}|${el.dataset.drug}`; render(); },
  "rm-no": () => { ui.confirmRemove = null; render(); },
  "rm-yes": async (el) => {
    ui.confirmRemove = null;
    ui.openLine = null;
    if (el.dataset.where === "picker") {
      sendWs({ type: "ui_remove", drug_id: el.dataset.drug });
      return;
    }
    try {
      const r = await api("/api/counter/remove-item", { rx_id: el.dataset.rx, drug_id: el.dataset.drug });
      ui.counterNotice = r.status === "REMOVED"
        ? `${r.drug_name} removed from ${r.rx_id}.${r.restocked_packs ? ` Put ${r.restocked_packs} back on the shelf (batch ${r.restocked.map((x) => x.batch_id).join(", ")}). Stock is already updated.` : ""}`
        : r.reason;
    } catch (e) { ui.counterNotice = e.message; }
    await fetchCounterView();
    render();
  },
  "rm-undo": async (el) => {
    try { await api("/api/counter/remove-item", { rx_id: el.dataset.rx, drug_id: el.dataset.drug, restore: true }); ui.counterNotice = ""; }
    catch (e) { ui.counterNotice = e.message; }
    await fetchCounterView();
    render();
  },
  "tap-pick": (el) => { ui.openLine = null; ui.pickerBusy = "Checking…"; sendWs({ type: "ui_pick", drug_id: el.dataset.drug, quantity: +el.dataset.qty }); renderNow(); },
  "form-receive": () => { const st = storeState(); st.form = { type: "receive" }; st.formErr = ""; render(); },
  "form-medicine": () => { const st = storeState(); st.form = { type: "medicine" }; st.formErr = ""; render(); },
  "form-close": () => { const st = storeState(); st.form = null; st.formErr = ""; render(); },
  "bill-clear": () => { const st = storeState(); Object.assign(st, { billQ: "", billFrom: "", billTo: "", billKind: "", billReturns: false }); storeLoad("bills"); },
  "bill-close": () => { const st = storeState(); st.billSel = null; st.billDetail = null; render(); },
  "day-print": () => window.print(),
  "exp-days": (el) => { const st = storeState(); st.expDays = +el.dataset.d; storeLoad("expiry"); },
  "sr-ask": (el) => { storeState().confirmSR = el.dataset.b; render(); },
  "sr-no": () => { storeState().confirmSR = null; render(); },
  "sr-yes": async (el) => {
    const st = storeState();
    st.confirmSR = null;
    try { await api("/api/store/expiry/return", { batch_id: el.dataset.b }); } catch (e) { st.formErr = e.message; }
    storeLoad("expiry");
  },
  "toast-close": () => { ui.toast = ""; render(); },
  "phone-back": () => { ui.phoneRxOpen = false; render(); },
  "toggle-filters": () => { const st = storeState(); st.filtersOpen = !st.filtersOpen; render(); }
};

function bindStoreEvents() {
  bindOwnerEvents();
  document.querySelectorAll("[data-act]").forEach((el) => {
    el.onclick = (e) => { e.preventDefault(); const fn = ACTIONS[el.dataset.act]; if (fn) fn(el); };
  });
  document.querySelectorAll("[data-store]").forEach((b) => {
    b.onclick = () => { const st = storeState(); st.section = b.dataset.store; st.loaded = {}; render(); };
  });
  document.querySelectorAll("[data-step]").forEach((b) => {
    b.onclick = () => {
      const inp = document.getElementById(b.dataset.step);
      if (!inp) return;
      inp.value = Math.max(1, Math.min(500, (parseInt(inp.value, 10) || 1) + +b.dataset.d));
      const [form] = b.dataset.step.split("-");
      if (form === "sale") { syncLineQty(saleState(), "sale-q"); render(); }
      else if (form === "nrx") syncLineQty(newRxState(), "nrx-q");
    };
  });
  // Live text fields -> state (no re-render needed except for search boxes)
  const bindText = (id, obj, key, rerender) => {
    const el = document.getElementById(id);
    if (el) el.oninput = () => { obj[key] = el.value; if (rerender) render(); };
  };
  if ((ui.tab === "counter" && ui.counterMode === "new_rx") || (ui.tab === "picker" && ui.pickerNewRx)) {
    const f = newRxState();
    bindText("nrx-name", f, "name", false);
    bindText("nrx-phone", f, "phone", false);
    bindText("nrx-doctor", f, "doctor", false);
    bindText("nrx-search", f, "search", true);
    const sel = document.getElementById("nrx-assign");
    if (sel) sel.onchange = () => { f.assign = sel.value; render(); };
    const nameEl = document.getElementById("nrx-name");
    if (nameEl) nameEl.addEventListener("input", () => {
      const btn = document.querySelector("[data-act=nrx-save]");
      if (btn) btn.disabled = !(f.lines.length && f.name.trim());
    });
    document.querySelectorAll("[id^=nrx-q-]").forEach((el) => { el.onchange = () => syncLineQty(f, "nrx-q"); });
  }
  if (ui.tab === "counter" && ui.counterMode === "sale") {
    const f = saleState();
    bindText("sale-name", f, "name", false);
    bindText("sale-phone", f, "phone", false);
    bindText("sale-search", f, "search", true);
    document.querySelectorAll("[id^=sale-q-]").forEach((el) => { el.onchange = () => { syncLineQty(f, "sale-q"); render(); }; });
  }
  document.querySelectorAll("[data-dictate]").forEach((b) => {
    b.onclick = () => {
      const key = b.dataset.dictate;
      dictate(key, async (text) => {
        if (key === "stock") { storeState().stockQ = text; render(); return; }
        try {
          await loadFormCatalog();
          const res = nrxOnPicker() ? await pickerApi("parse-items", { text }) : await api("/api/counter/parse-items", { text });
          addItems(key === "sale" ? saleState() : newRxState(), res.items);
        } catch (e) { ui.toast = e.message; }
        render();
      });
    };
  });

  if (ui.tab !== "store") return;
  const st = storeState();
  const ss = document.getElementById("stock-search");
  if (ss) ss.oninput = () => { st.stockQ = ss.value; render(); };
  document.querySelectorAll("[data-expand]").forEach((tr) => {
    const go = () => { st.expanded[tr.dataset.expand] = !st.expanded[tr.dataset.expand]; render(); };
    tr.onclick = go;
    tr.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } };
  });
  const fr = document.getElementById("form-receive");
  if (fr) fr.onsubmit = async (e) => {
    e.preventDefault();
    try {
      await api("/api/store/stock/receive", { drug_id: fr.querySelector("#rcv-drug").value, quantity: num("rcv-qty", 0),
        expiry: fr.querySelector("#rcv-exp").value, batch_id: fr.querySelector("#rcv-batch").value, rack: fr.querySelector("#rcv-rack").value });
      st.form = null; st.formErr = "";
      storeLoad("stock");
    } catch (err) { st.formErr = err.message; render(); }
  };
  const fm = document.getElementById("form-medicine");
  if (fm) fm.onsubmit = async (e) => {
    e.preventDefault();
    const v = (id) => fm.querySelector(id).value;
    try {
      const d = await api("/api/store/medicines", { name: v("#med-name"), generic: v("#med-generic"), strength: v("#med-strength"), form: v("#med-form"),
        units_per_pack: num("med-units", 1), schedule: v("#med-schedule"), mrp_inr: parseFloat(v("#med-mrp")), gst_pct: parseFloat(v("#med-gst")),
        cold_chain: fm.querySelector("#med-cold").checked });
      st.form = { type: "receive", drug_id: d.drug_id };
      st.formErr = "";
      ui.toast = `${d.name} added as ${d.drug_id}. Now receive its first stock.`;
      await storeLoad("stock");
    } catch (err) { st.formErr = err.message; render(); }
  };
  const bf = document.getElementById("bill-filters");
  if (bf) bf.onsubmit = (e) => {
    e.preventDefault();
    st.billQ = bf.querySelector("#bill-q").value.trim();
    st.billFrom = bf.querySelector("#bill-from").value;
    st.billTo = bf.querySelector("#bill-to").value;
    st.billKind = bf.querySelector("#bill-kind").value;
    st.billReturns = bf.querySelector("#bill-returns").checked;
    storeLoad("bills");
  };
  document.querySelectorAll("[data-bill]").forEach((tr) => {
    const go = async () => {
      st.billSel = tr.dataset.bill; st.retQty = {}; st.retReason = ""; st.formErr = "";
      try { st.billDetail = await api(`/api/store/bills/${encodeURIComponent(st.billSel)}`); } catch (e2) { st.formErr = e2.message; }
      render();
    };
    tr.onclick = go;
    tr.onkeydown = (e) => { if (e.key === "Enter") go(); };
  });
  const rf = document.getElementById("form-return");
  if (rf) {
    rf.querySelectorAll("input[id^=ret-]").forEach((inp) => {
      inp.oninput = () => {
        if (inp.id === "ret-reason") st.retReason = inp.value;
        else st.retQty[inp.id.slice(4)] = inp.value;
      };
    });
    rf.onsubmit = async (e) => {
      e.preventDefault();
      const items = st.billDetail.lines.map((l) => ({ line_index: l.line_index, qty: num(`ret-${l.line_index}`, 0) })).filter((x) => x.qty > 0);
      try {
        const r = await api(`/api/store/bills/${encodeURIComponent(st.billSel)}/return`, { items, reason: document.getElementById("ret-reason").value });
        ui.toast = `Return ${r.return_id} done. Refund ${inr(r.refund_inr)}. Stock updated.`;
        st.retQty = {}; st.retReason = ""; st.formErr = "";
        storeLoad("bills");
      } catch (err) { st.formErr = err.message; render(); }
    };
  }
  const dd = document.getElementById("day-date");
  if (dd) dd.onchange = () => { st.dayDate = dd.value || todayLocal(); st.day = null; storeLoad("day"); };
}

// --- Events ---

function bindEvents() {
  document.querySelectorAll("[data-tab]").forEach((b) => {
    b.onclick = () => {
      ui.tab = b.dataset.tab;
      if (ui.tab === "counter") {
        fetchCounterView();
        // A finished form (prescription sent / sale done) shouldn't greet you when you come back
        if ((ui.counterMode === "new_rx" && ui.newRx?.done) || (ui.counterMode === "sale" && ui.sale?.done)) ui.counterMode = "board";
      }
      if (ui.tab === "store") storeState().loaded = {};
      render();
    };
  });
  document.querySelectorAll("[data-insights]").forEach((b) => {
    b.onclick = () => { ui.insightsTab = b.dataset.insights; render(); };
  });

  const pickerSel = document.getElementById("picker-select");
  if (pickerSel) {
    pickerSel.onchange = async (e) => {
      await startSession(e.target.value);
      ui.messages = [{ role: "agent", text: "Picker switched. Parcha kholiye." }];
      if (ws) ws.close();
    };
  }

  const on = (id, fn, ev = "onclick") => { const el = document.getElementById(id); if (el) el[ev] = fn; };

  on("btn-reset", resetDemo);
  on("btn-mic", toggleMic);
  on("btn-demo", () => { ui.demoOpen = !ui.demoOpen; localStorage.setItem("shiftmate_rx_demo_open", ui.demoOpen ? "1" : "0"); render(); });
  on("btn-chat-toggle", () => { ui.showChat = !ui.showChat; render(); scrollChat(); });
  on("btn-type", () => { ui.showType = true; renderNow(); const i = document.getElementById("utterance-input"); if (i) i.focus(); });
  on("btn-type-close", () => { ui.showType = false; render(); });

  on("chk-tts", (e) => { ui.ttsEnabled = e.target.checked; }, "onchange");
  on("chk-bystander", (e) => {
    ui.bystanderMode = e.target.checked;
    // Typed / scripted turns carry the flag per message; live mic audio uses this session-level label
    sendWs({ type: "set_bystander", enabled: ui.bystanderMode });
  }, "onchange");
  on("chk-2nd-mismatch", (e) => {
    ui.secondListenerMismatch = e.target.checked;
    sendWs({ type: "set_test_flags", second_listener_override: ui.secondListenerMismatch ? "Metronidazole 400 do strip" : "" });
  }, "onchange");
  on("chk-store-down", (e) => sendWs({ type: "set_test_flags", store_outage: e.target.checked }), "onchange");
  on("chk-ptt", (e) => { ui.pttMode = e.target.checked; render(); }, "onchange");

  const form = document.getElementById("utterance-form");
  if (form) {
    form.onsubmit = (e) => {
      e.preventDefault();
      const inp = document.getElementById("utterance-input");
      sendUtterance(inp.value, false);
      inp.value = "";
    };
  }
  on("btn-barge-send", () => sendUtterance("Paracetamol 650 do strip", true));

  document.querySelectorAll("[data-chip]").forEach((c) => {
    c.onclick = () => {
      const item = DEMO_CHIPS[Number(c.dataset.chip)];
      if (item) sendUtterance(item.text, item.barge);
    };
  });
  document.querySelectorAll("[data-open-rx]").forEach((b) => {
    b.onclick = () => sendUtterance(rxSpoken(b.dataset.openRx));
  });
  document.querySelectorAll("[data-ack]").forEach((b) => {
    b.onclick = () => { const p = ACK_PHRASE[b.dataset.ack]; if (p) { ui.pickerBusy = "Saving…"; sendUtterance(p); renderNow(); } };
  });

  on("btn-confirm-now", () => { ui.pickerBusy = "Saving…"; sendWs({ type: "ui_confirm" }); renderNow(); });
  on("btn-undo-now", () => { ui.pickerBusy = "Undoing…"; sendWs({ type: "ui_undo" }); renderNow(); });

  document.querySelectorAll("[data-line]").forEach((li) => {
    const go = (e) => {
      if (e.target.closest("button")) return;   // buttons inside the open line do their own thing
      ui.openLine = ui.openLine === li.dataset.line ? null : li.dataset.line;
      if (ui.confirmRemove && ui.confirmRemove !== ui.openLine) ui.confirmRemove = null;
      render();
    };
    li.onclick = go;
    li.onkeydown = (e) => { if ((e.key === "Enter" || e.key === " ") && e.target === li) { e.preventDefault(); go(e); } };
  });
  document.querySelectorAll("[data-select-rx]").forEach((b) => {
    b.onclick = () => { ui.selectedRx = b.dataset.selectRx; ui.billMsg = ""; ui.phoneRxOpen = true; render(); window.scrollTo(0, 0); };
  });
  document.querySelectorAll("[data-evidence]").forEach((b) => {
    b.onclick = () => {
      ui.openEvidence = ui.openEvidence || {};
      ui.openEvidence[b.dataset.evidence] = !ui.openEvidence[b.dataset.evidence];
      render();
    };
  });
  document.querySelectorAll(".btn-sup-approve").forEach((b) => {
    b.onclick = () => counterDecide(b.dataset.id, true);
  });
  document.querySelectorAll(".btn-sup-reject").forEach((b) => {
    b.onclick = () => counterDecide(b.dataset.id, false);
  });
  document.querySelectorAll(".btn-bill").forEach((b) => {
    b.onclick = () => { b.disabled = true; verifyAndBill(b.dataset.rx); };
  });

  on("btn-end-shift", runEndShiftLearning);
  on("btn-rollback", rollbackMemory);
  on("btn-shift-summary", fetchShiftSummary);
  document.querySelectorAll("[data-speak-summary]").forEach((b) => {
    b.onclick = () => speakBrowserTTS(ui.shiftSummary.technicians[+b.dataset.speakSummary].text);
  });
  on("btn-run-eval", runEvalSuite);

  const btnPtt = document.getElementById("btn-ptt");
  if (btnPtt) {
    const down = () => { ui.pttHeld = true; btnPtt.classList.add("on"); };
    const up = () => {
      if (!ui.pttHeld) return;
      ui.pttHeld = false;
      btnPtt.classList.remove("on");
      sendWs({ type: "speech_end" });
    };
    btnPtt.onpointerdown = down;
    btnPtt.onpointerup = up;
    btnPtt.onpointerleave = up;
  }

  bindStoreEvents();
  ACTIONS["notice-close"] = () => { ui.counterNotice = ""; render(); };

  const copyBtn = document.getElementById("btn-copy-token");
  if (copyBtn) copyBtn.onclick = async () => {
    try { await navigator.clipboard.writeText(reviewerToken); copyBtn.textContent = "Copied"; }
    catch (_) { const r = document.createRange(); r.selectNodeContents(document.getElementById("reviewer-token")); getSelection().removeAllRanges(); getSelection().addRange(r); copyBtn.textContent = "Selected: press Ctrl+C"; }
  };
  const useBtn = document.getElementById("btn-use-token");
  if (useBtn) useBtn.onclick = () => {
    const inp = document.getElementById("counter-token-input");
    if (inp) inp.value = reviewerToken;
    document.getElementById("counter-token-form").requestSubmit();
  };
  const counterForm = document.getElementById("counter-token-form");
  if (counterForm) {
    counterForm.onsubmit = async (e) => {
      e.preventDefault();
      ui.counterToken = document.getElementById("counter-token-input").value.trim();
      localStorage.setItem("shiftmate_rx_counter_token", ui.counterToken);
      ui.counterError = "";
      await fetchCounterView();
      if (!ui.counterError) connectCounterSocket();
      render();
    };
  }
}

renderNow();
(async () => {
  await startSession(ui.pickerId);
  connectSocket();
  if (ui.counterToken) { await fetchCounterView(); connectCounterSocket(); }
  pollHealth().then(render);
  setInterval(() => pollHealth().then(() => { if (ui.tab === "insights") render(); }), 10000);
})();
