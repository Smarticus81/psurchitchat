/* Senior Reviewer — voice loop (OpenAI Realtime over WebRTC, browser-direct).
 *
 * Wiring (documented choice, see review/router.py):
 *   1. POST /review/{run}/voice-session mints an ephemeral client secret;
 *      session instructions + tools are configured server-side and cannot
 *      be altered from the browser.
 *   2. The browser opens an RTCPeerConnection straight to the Realtime
 *      API (mic track up, agent audio track down, "oai-events" data
 *      channel for JSON events).
 *   3. Function calls arrive on the data channel; the browser relays each
 *      to POST /review/{run}/tool and returns the JSON result as the
 *      function_call_output, then requests the next response.
 *   4. Barge-in: semantic VAD with interrupt_response is configured
 *      server-side — user speech cuts agent audio at the API; we just
 *      reflect the state in the HUD.
 */
"use strict";

const voice = {
  pc: null,
  dc: null,
  micStream: null,
  audioEl: null,
  paused: false,

  setHud(state, label) {
    const hud = document.getElementById("hud-state");
    hud.dataset.state = state;
    document.getElementById("hud-label").textContent = label || state;
  },

  async start() {
    this.setHud("connecting", "connecting…");
    let session;
    try {
      const resp = await fetch(`/review/${RUN_ID}/voice-session`, { method: "POST" });
      if (!resp.ok) {
        const detail = await resp.json().catch(() => ({}));
        throw new Error(detail.detail || `voice-session ${resp.status}`);
      }
      session = await resp.json();
    } catch (err) {
      this.setHud("error", String(err.message || err));
      return;
    }

    try {
      this.micStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (err) {
      this.setHud("error", "microphone denied");
      return;
    }

    const pc = new RTCPeerConnection();
    this.pc = pc;
    this.micStream.getTracks().forEach((t) => pc.addTrack(t, this.micStream));

    this.audioEl = new Audio();
    this.audioEl.autoplay = true;
    pc.ontrack = (ev) => { this.audioEl.srcObject = ev.streams[0]; };

    const dc = pc.createDataChannel("oai-events");
    this.dc = dc;
    dc.onmessage = (ev) => this.handleEvent(JSON.parse(ev.data));
    dc.onopen = () => {
      this.setHud("listening", "listening");
      document.getElementById("btn-voice").textContent = "Voice connected";
      document.getElementById("btn-voice").disabled = true;
      document.getElementById("btn-pause").disabled = false;
      document.getElementById("btn-end").disabled = false;
      // Kick off the agent-led walkthrough.
      this.sendUserText(
        "Please begin the review walkthrough now. Start with your opening " +
        "statement and the first agenda stop.");
    };

    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    // The model is fixed in the minted session config; the calls
    // endpoint takes only the SDP offer.
    const sdpResp = await fetch(
      session.webrtc_url, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${session.client_secret}`,
          "Content-Type": "application/sdp",
        },
        body: offer.sdp,
      });
    if (!sdpResp.ok) {
      this.setHud("error", `webrtc ${sdpResp.status}`);
      return;
    }
    await pc.setRemoteDescription({ type: "answer", sdp: await sdpResp.text() });
  },

  send(obj) {
    if (this.dc && this.dc.readyState === "open") {
      this.dc.send(JSON.stringify(obj));
    }
  },

  sendUserText(text) {
    this.send({
      type: "conversation.item.create",
      item: {
        type: "message", role: "user",
        content: [{ type: "input_text", text }],
      },
    });
    this.send({ type: "response.create" });
  },

  async handleEvent(ev) {
    switch (ev.type) {
      case "input_audio_buffer.speech_started":
        this.setHud("listening", "listening (you)");
        break;
      case "response.created":
        this.setHud("speaking", "agent speaking");
        break;
      case "response.done":
        this.setHud("listening", "listening");
        break;
      case "response.output_item.done":
        if (ev.item && ev.item.type === "function_call") {
          await this.runTool(ev.item);
        }
        break;
      case "error":
        console.error("realtime error", ev);
        this.setHud("error", (ev.error && ev.error.message) || "realtime error");
        break;
    }
  },

  async runTool(item) {
    let args = {};
    try { args = JSON.parse(item.arguments || "{}"); } catch (_) { /* noop */ }
    if (item.name === "navigate" || item.name === "get_section") {
      this.updateHudStop(args.section_id || args.anchor_id);
    }
    const out = await window.callTool(item.name, args);
    this.send({
      type: "conversation.item.create",
      item: {
        type: "function_call_output",
        call_id: item.call_id,
        output: JSON.stringify(out),
      },
    });
    this.send({ type: "response.create" });
  },

  updateHudStop(label) {
    if (label) document.getElementById("hud-stop").textContent = label;
  },

  togglePause() {
    this.paused = !this.paused;
    if (this.micStream) {
      this.micStream.getAudioTracks().forEach((t) => { t.enabled = !this.paused; });
    }
    if (this.audioEl) this.audioEl.muted = this.paused;
    document.getElementById("btn-pause").textContent =
      this.paused ? "Resume" : "Pause";
    this.setHud(this.paused ? "idle" : "listening",
      this.paused ? "paused" : "listening");
  },
};

window.voice = voice;
document.getElementById("btn-voice").onclick = () => voice.start();
document.getElementById("btn-pause").onclick = () => voice.togglePause();
