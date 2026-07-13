/* Senior Reviewer — review UI core.
 *
 * Owns: pack + document loading, the section/agenda rails, the control
 * WebSocket, and the viewport command surface the server drives:
 *   scrollToAnchor(id), highlight(ids), clearHighlights(),
 *   flashTable(id, rowIds), nextPage()/prevPage(), openSection(sectionId)
 * plus live DOM patches, inline edit-diff previews, and the edit ledger.
 */
"use strict";

const RUN_ID = document.body.dataset.runId;
const $ = (sel) => document.querySelector(sel);

const state = {
  pack: null,
  ws: null,
  currentSection: null,
  ledger: [],
};

/* ── Viewport command surface (server-drivable) ─────────────────── */

/* Smooth scroll with an instant fallback: throttled/backgrounded rendering
 * contexts suspend smooth-scroll animations, so verify movement and jump
 * if the element still isn't in view. */
function scrollToEl(el, block = "center") {
  el.scrollIntoView({ behavior: "smooth", block });
  setTimeout(() => {
    const r = el.getBoundingClientRect();
    if (r.bottom < 0 || r.top > window.innerHeight) {
      const vp = $("#viewport");
      const prev = vp.style.scrollBehavior;
      vp.style.scrollBehavior = "auto";
      el.scrollIntoView({ block });
      vp.style.scrollBehavior = prev;
    }
  }, 450);
}

const viewport = {
  scrollToAnchor(id) {
    const el = document.getElementById(id);
    if (!el) return false;
    viewport.clearHighlights();
    scrollToEl(el);
    el.classList.add("anchor-highlight");
    const section = el.closest(".psur-page");
    if (section) railActivate(section.id);
    return true;
  },
  highlight(ids) {
    (Array.isArray(ids) ? ids : [ids]).forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.classList.add("anchor-highlight");
    });
  },
  clearHighlights() {
    document.querySelectorAll(".anchor-highlight")
      .forEach((el) => el.classList.remove("anchor-highlight"));
  },
  flashTable(id, rowIds) {
    const table = document.getElementById(id);
    if (table) table.classList.add("flash");
    (rowIds || []).forEach((rid) => {
      const row = document.getElementById(rid);
      if (row) row.classList.add("flash");
    });
    setTimeout(() => document.querySelectorAll(".flash")
      .forEach((el) => el.classList.remove("flash")), 2600);
  },
  openSection(sectionId) {
    const entry = state.pack.section_map.find(
      (s) => s.section === sectionId || s.letter === sectionId);
    if (entry) viewport.scrollToAnchor(entry.anchor);
  },
  _pages() { return [...document.querySelectorAll(".psur-page")]; },
  _currentPageIndex() {
    const pages = viewport._pages();
    const mid = window.innerHeight / 2;
    let best = 0, bestDist = Infinity;
    pages.forEach((p, i) => {
      const r = p.getBoundingClientRect();
      const dist = Math.abs(r.top + r.height / 2 - mid);
      if (dist < bestDist) { bestDist = dist; best = i; }
    });
    return best;
  },
  nextPage() {
    const pages = viewport._pages();
    const i = Math.min(viewport._currentPageIndex() + 1, pages.length - 1);
    scrollToEl(pages[i], "start");
  },
  prevPage() {
    const pages = viewport._pages();
    const i = Math.max(viewport._currentPageIndex() - 1, 0);
    scrollToEl(pages[i], "start");
  },
};
window.viewport = viewport; // manual driving from the console / test panel

/* ── Boot ───────────────────────────────────────────────────────── */

async function boot() {
  $("#run-id").textContent = RUN_ID;
  let packResp = await fetch(`/review/${RUN_ID}/pack`);
  if (packResp.status === 409 || packResp.status === 404) {
    // Pack not built yet — build it now.
    const build = await fetch(`/review/${RUN_ID}/pack`, { method: "POST" });
    if (!build.ok) {
      $("#document").innerHTML =
        `<div class="psur-page"><p>Could not build the review pack: ` +
        `${(await build.text())}</p></div>`;
      return;
    }
    packResp = await fetch(`/review/${RUN_ID}/pack`);
  }
  state.pack = await packResp.json();
  $("#device-name").textContent = state.pack.device_name || "";

  const doc = await fetch(`/review/${RUN_ID}/document`);
  $("#document").innerHTML = await doc.text();

  renderRails();
  renderFindings();
  renderOpenItems();
  connectWS();
}

/* ── Rails ──────────────────────────────────────────────────────── */

function railActivate(anchorId) {
  document.querySelectorAll("#section-list li").forEach((li) =>
    li.classList.toggle("active", li.dataset.anchor === anchorId));
}

function renderRails(agenda) {
  const stops = agenda || state.pack.agenda;
  const agendaList = $("#agenda-list");
  agendaList.innerHTML = "";
  stops.forEach((stop) => {
    const li = document.createElement("li");
    li.dataset.stopId = stop.stop_id;
    if (stop.state === "complete") li.classList.add("complete");
    li.textContent = stop.title;
    if (stop.attention) {
      const b = document.createElement("span");
      b.className = "badge";
      b.title = (stop.attention_reasons || []).join("; ");
      b.textContent = "!";
      li.appendChild(b);
    }
    li.onclick = () => stop.anchor && viewport.scrollToAnchor(stop.anchor);
    agendaList.appendChild(li);
  });

  const sectionList = $("#section-list");
  sectionList.innerHTML = "";
  const cover = document.createElement("li");
  cover.textContent = "Cover page";
  cover.dataset.anchor = "cover";
  cover.onclick = () => viewport.scrollToAnchor("cover");
  sectionList.appendChild(cover);
  state.pack.section_map.forEach((s) => {
    const li = document.createElement("li");
    li.textContent = `${s.letter} — ${s.header_text.replace(/^Section [A-M]:\s*/, "")}`;
    li.dataset.anchor = s.anchor;
    li.onclick = () => viewport.scrollToAnchor(s.anchor);
    sectionList.appendChild(li);
  });
}

function renderFindings() {
  const ul = $("#findings-list");
  ul.innerHTML = "";
  state.pack.findings_register.forEach((f) => {
    const li = document.createElement("li");
    li.className = `sev-${f.severity}`;
    li.innerHTML = `<span class="meta">${f.severity.toUpperCase()}` +
      `${f.section ? " · " + f.section : ""}</span>${escapeHtml(f.message)}`;
    if (f.anchors.length) li.onclick = () => viewport.scrollToAnchor(f.anchors[0]);
    ul.appendChild(li);
  });
}

function renderOpenItems() {
  const ul = $("#open-list");
  ul.innerHTML = "";
  state.pack.open_items.forEach((o) => {
    const li = document.createElement("li");
    li.innerHTML = `<span class="meta">${o.sentinel} · ${o.section}</span>` +
      escapeHtml(o.context);
    li.onclick = () => viewport.scrollToAnchor(o.anchor);
    ul.appendChild(li);
  });
}

function addFollowup(item) {
  const li = document.createElement("li");
  li.innerHTML = `<span class="meta">${item.id} · ${item.anchor}</span>` +
    escapeHtml(item.note);
  li.onclick = () => viewport.scrollToAnchor(item.anchor);
  $("#followup-list").appendChild(li);
}

/* ── Control WebSocket ──────────────────────────────────────────── */

function connectWS() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/review/${RUN_ID}/control`);
  state.ws = ws;
  ws.onmessage = (ev) => handleControl(JSON.parse(ev.data));
  ws.onclose = () => setTimeout(connectWS, 2000);
  setInterval(() => { if (ws.readyState === 1) ws.send("ping"); }, 25000);
}

function handleControl(msg) {
  switch (msg.type) {
    case "viewport":
      if (msg.command === "scrollToAnchor") viewport.scrollToAnchor(msg.anchor);
      else if (msg.command === "highlight") viewport.highlight(msg.anchors);
      else if (msg.command === "clearHighlights") viewport.clearHighlights();
      else if (msg.command === "flashTable") viewport.flashTable(msg.anchor, msg.rows);
      break;
    case "dom_patch": applyDomPatch(msg); break;
    case "edit_diff": showDiffPreview(msg.diff); break;
    case "edit_rejected": removeDiffPreview(msg.diff_id); break;
    case "ledger": addLedgerEntry(msg.entry); break;
    case "agenda": renderRails(msg.agenda); break;
    case "followup": addFollowup(msg.item); break;
    case "session_summary": showSummary(msg.summary); break;
    case "pong": break;
  }
}

/* ── Live edits ─────────────────────────────────────────────────── */

function applyDomPatch(msg) {
  const section = document.getElementById(msg.section_anchor);
  if (!section) return;
  const tmp = document.createElement("div");
  tmp.innerHTML = msg.html;
  section.replaceWith(tmp.firstElementChild);
  const edited = document.getElementById(msg.edited_anchor);
  if (edited) {
    edited.classList.add("edit-pulse");
    scrollToEl(edited);
  }
}

function showDiffPreview(diff) {
  removeDiffPreview(diff.diff_id);
  const target = document.getElementById(diff.anchor);
  if (!target) return;
  const box = document.createElement("div");
  box.className = "diff-preview";
  box.id = `preview-${diff.diff_id}`;
  box.innerHTML =
    `<span class="old">${escapeHtml(diff.old_text)}</span>` +
    `<span class="new">${escapeHtml(diff.new_text)}</span>` +
    `<span class="rationale">${escapeHtml(diff.rationale || "")}</span>`;
  const apply = document.createElement("button");
  apply.className = "btn sm primary";
  apply.textContent = "Apply";
  apply.onclick = () => callTool("apply_edit", { diff_id: diff.diff_id });
  const reject = document.createElement("button");
  reject.className = "btn sm";
  reject.textContent = "Reject";
  reject.onclick = () => callTool("reject_edit", { diff_id: diff.diff_id });
  box.append(apply, document.createTextNode(" "), reject);
  target.after(box);
  scrollToEl(target);
}

function removeDiffPreview(diffId) {
  const box = document.getElementById(`preview-${diffId}`);
  if (box) box.remove();
}

function addLedgerEntry(entry) {
  state.ledger.push(entry);
  removeDiffPreview(entry.diff_id);
  const li = document.createElement("li");
  const delta = entry.validation_delta || {};
  const introduced = (delta.findings_introduced || []).length;
  li.innerHTML =
    `<span class="meta">${entry.ts} · ${entry.anchor} · ${entry.initiator}</span>` +
    `<span class="old">${escapeHtml(entry.before_text)}</span><br>` +
    `<span class="new">${escapeHtml(entry.after_text)}</span>` +
    (introduced ? `<br><span class="meta">⚠ introduced ${introduced} finding(s)</span>` : "");
  li.onclick = () => viewport.scrollToAnchor(entry.anchor);
  $("#ledger-list").appendChild(li);
}

/* ── Tool endpoint (shared with voice.js) ───────────────────────── */

async function callTool(name, args) {
  const resp = await fetch(`/review/${RUN_ID}/tool`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, arguments: args || {} }),
  });
  return resp.json();
}
window.callTool = callTool;

/* ── Session controls ───────────────────────────────────────────── */

$("#btn-end").onclick = async () => {
  if (window.voice) window.voice.sendUserText("End the review now.");
  const out = await callTool("end_review", {});
  if (out.ok) showSummary(out.result);
};

function showSummary(summary) {
  $("#summary-body").textContent = JSON.stringify(summary, null, 2);
  $("#summary-modal").classList.remove("hidden");
}

/* ── Drawer tabs + debug panel ──────────────────────────────────── */

document.querySelectorAll(".drawer-tabs .tab").forEach((tab) => {
  tab.onclick = () => {
    document.querySelectorAll(".drawer-tabs .tab").forEach((t) =>
      t.classList.toggle("active", t === tab));
    document.querySelectorAll(".tab-pane").forEach((p) =>
      p.classList.toggle("active", p.id === `tab-${tab.dataset.tab}`));
  };
});

document.querySelectorAll("#debug-panel [data-cmd]").forEach((btn) => {
  btn.onclick = () => {
    const anchor = $("#dbg-anchor").value.trim();
    const cmd = btn.dataset.cmd;
    if (cmd === "scrollToAnchor") viewport.scrollToAnchor(anchor);
    else if (cmd === "highlight") viewport.highlight([anchor]);
    else if (cmd === "clearHighlights") viewport.clearHighlights();
    else if (cmd === "flashTable") viewport.flashTable(anchor, []);
    else if (cmd === "nextPage") viewport.nextPage();
    else if (cmd === "prevPage") viewport.prevPage();
  };
});

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

boot();
