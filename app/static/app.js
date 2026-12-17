// Browser side of Live Data Analyst: microphone, screen frames, playback, and the event log.
const $ = (id) => document.getElementById(id);
let ws, micCtx, playCtx, micStream, screenStream, frameTimer, playHead = 0, framesSent = 0;
const OUT_RATE = 24000;   // both providers return 24 kHz PCM
const MAX_EDGE = 1280;    // Google's screen-share guidance: up to 1280 px, JPEG quality 0.8

// AudioWorklet: hand raw mic samples to the page in ~100 ms blocks.
const WORKLET = `
class Tap extends AudioWorkletProcessor {
  constructor() { super(); this.buf = []; this.n = 0; }
  process(inputs) {
    const ch = inputs[0][0];
    if (ch) { this.buf.push(new Float32Array(ch)); this.n += ch.length;
      if (this.n >= sampleRate / 10) { this.port.postMessage(this.buf); this.buf = []; this.n = 0; } }
    return true;
  }
}
registerProcessor("tap", Tap);`;

function toPcm16(blocks) {
  const n = blocks.reduce((a, b) => a + b.length, 0);
  const out = new Int16Array(n); let i = 0, peak = 0;
  for (const b of blocks) for (const s of b) { const v = Math.max(-1, Math.min(1, s)); out[i++] = v * 32767; peak = Math.max(peak, Math.abs(v)); }
  $("lvl").style.width = Math.min(100, peak * 140) + "%";
  return out.buffer;
}
function b64(buf) {  // chunked, so a ~100 KB JPEG doesn't overflow fromCharCode's argument limit
  const u8 = new Uint8Array(buf); let s = "";
  for (let i = 0; i < u8.length; i += 0x8000) s += String.fromCharCode.apply(null, u8.subarray(i, i + 0x8000));
  return btoa(s);
}
const send = (obj) => ws && ws.readyState === 1 && ws.send(JSON.stringify(obj));

function playPcm(base64) {
  const bytes = Uint8Array.from(atob(base64), (c) => c.charCodeAt(0));
  const pcm = new Int16Array(bytes.buffer);
  const buf = playCtx.createBuffer(1, pcm.length, OUT_RATE);
  const ch = buf.getChannelData(0);
  for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 32768;
  const src = playCtx.createBufferSource();
  src.buffer = buf; src.connect(playCtx.destination);
  playHead = Math.max(playHead, playCtx.currentTime + 0.05);
  src.start(playHead); playHead += buf.duration;
}

// Rolling captions: one row per speaker turn, split after a pause (Google's duplex guide pattern).
let lastCap = null;
function caption(source, text) {
  const box = $("captions"); box.querySelector(".empty")?.remove();
  const now = performance.now();
  if (!lastCap || lastCap.source !== source || now - lastCap.t > 900) {
    const div = document.createElement("div"); div.className = `cap ${source}`;
    div.innerHTML = `<b>${source === "user" ? "You" : "Agent"}</b><span></span>`;
    box.appendChild(div); lastCap = { source, el: div.querySelector("span"), t: now };
    while (box.children.length > 6) box.firstChild.remove();
  }
  lastCap.el.textContent += text; lastCap.t = now;
}

function logEvent(cls, html) {
  const div = document.createElement("div"); div.className = `ev ${cls}`; div.innerHTML = html;
  $("log").prepend(div);
}

function showReport(r) {
  $("report").classList.remove("empty");
  $("report").innerHTML = `<div>${r.start_date} to ${r.end_date}</div><div class="market">${r.market}</div>` +
    `Net sales £${Number(r.net_sales).toLocaleString("en-GB")}, cancellation rate ${r.cancellation_rate_pct}%\n\n${r.summary}\n\nLimitation: ${r.limitations}`;
}

// A tiny thumbnail diff decides whether the screen "changed" (used to refresh GPT-Live's backend screenshot).
let lastThumb = null;
function changedSince(canvas) {
  const t = document.createElement("canvas"); t.width = 32; t.height = 18;
  t.getContext("2d").drawImage(canvas, 0, 0, 32, 18);
  const px = t.getContext("2d").getImageData(0, 0, 32, 18).data;
  let diff = lastThumb ? 0 : Infinity;
  if (lastThumb) for (let i = 0; i < px.length; i += 4) diff += Math.abs(px[i] - lastThumb[i]);
  lastThumb = px;
  return diff > 32 * 18 * 4;
}

async function start() {
  const provider = document.querySelector("input[name=p]:checked").value;
  $("start").disabled = true; $("status").textContent = "Connecting";
  screenStream = await navigator.mediaDevices.getDisplayMedia({ video: { frameRate: 5 }, audio: false });
  micStream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  playCtx = new AudioContext({ sampleRate: OUT_RATE });
  ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws?provider=${provider}`);
  ws.onmessage = async (m) => {
    const e = JSON.parse(m.data);
    if (e.type === "ready") {
      $("status").textContent = `Live: ${e.provider}`; $("stop").disabled = false;
      micCtx = new AudioContext({ sampleRate: e.input_rate });
      await micCtx.audioWorklet.addModule(URL.createObjectURL(new Blob([WORKLET], { type: "text/javascript" })));
      const tap = new AudioWorkletNode(micCtx, "tap");
      tap.port.onmessage = (ev) => send({ type: "audio", data: b64(toPcm16(ev.data)) });
      micCtx.createMediaStreamSource(micStream).connect(tap);
      startFrames();
    } else if (e.type === "audio") playPcm(e.data);
    else if (e.type === "transcript") caption(e.source, e.text);
    else if (e.type === "tool_start") logEvent("", `<b>${e.name}</b> ${JSON.stringify(e.arguments)}`);
    else if (e.type === "tool_end") logEvent(e.superseded ? "stale" : e.is_error ? "err" : "",
      `${e.name} returned${e.superseded ? " after the request changed (flagged as stale)" : ""}${e.is_error ? ": " + JSON.stringify(e.result) : ""}`);
    else if (e.type === "report") { showReport(e.report); logEvent("save", "Recommendation saved"); }
    else if (e.type === "usage") $("secs").textContent = e.usage.seconds ?? ((e.usage.total_audio_seconds || 0) + (e.usage.total_audio_video_seconds || 0));
    else if (e.type === "provider_error") logEvent("err", `Provider error: ${JSON.stringify(e.error).slice(0, 300)}`);
    else if (e.type === "closed") $("status").textContent = "Ended";
    if (e.task_version !== undefined) $("ver").textContent = e.task_version;
  };
  ws.onclose = () => stop(false);
  screenStream.getVideoTracks()[0].onended = () => stop(true);
}

function startFrames() {
  const video = document.createElement("video");
  video.srcObject = screenStream; video.muted = true; video.play();
  const canvas = document.createElement("canvas");
  frameTimer = setInterval(() => {
    if (!video.videoWidth) return;
    const k = Math.min(1, MAX_EDGE / Math.max(video.videoWidth, video.videoHeight));
    canvas.width = Math.round(video.videoWidth * k); canvas.height = Math.round(video.videoHeight * k);
    canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
    const changed = changedSince(canvas);
    canvas.toBlob(async (blob) => {
      send({ type: "frame", changed, data: b64(await blob.arrayBuffer()) });
      $("frames").textContent = ++framesSent;
    }, "image/jpeg", 0.8);
  }, 1000);  // 1 FPS: Duplex drops faster frames silently
}

function stop(notify = true) {
  if (notify) send({ type: "stop" });
  clearInterval(frameTimer);
  // Stop (not mute) the screen track: a muted track keeps sending black frames that bill as video.
  screenStream?.getTracks().forEach((t) => t.stop());
  micStream?.getTracks().forEach((t) => t.stop());
  micCtx?.close(); micCtx = null;
  $("start").disabled = false; $("stop").disabled = true;
}

$("start").onclick = () => start().catch((err) => { $("status").textContent = "Permission or connection error"; logEvent("err", err.message); $("start").disabled = false; });
$("stop").onclick = () => stop(true);
