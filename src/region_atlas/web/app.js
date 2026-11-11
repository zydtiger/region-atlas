"use strict";

const LAYER_COLORS = {
  research: "#1f6feb", capital: "#b5651d", talent: "#2e8b57", policy: "#8e44ad", opinion: "#c0392b",
};
const state = { layer: "research", topic: "topic:*", start: null, end: null, places: [], cards: [], digs: [] };
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const fmt = (v) => (Math.abs(v) >= 1e6 ? (v / 1e6).toFixed(1) + "M" : Math.abs(v) >= 1e4 ? (v / 1e3).toFixed(0) + "k" : Number.isInteger(v) ? String(v) : v.toFixed(1));

const map = new maplibregl.Map({
  container: "map",
  style: "https://tiles.openfreemap.org/styles/positron",
  center: [40, 32],
  zoom: 1.4,
  attributionControl: { compact: true },
});
map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");

// ---------- geometry ----------
function arc(a, b, n = 40) {
  const [x1, y1] = [a.lon, a.lat], [x2, y2] = [b.lon, b.lat];
  let dx = x2 - x1;
  if (Math.abs(dx) > 180) dx -= Math.sign(dx) * 360; // go the short way round
  const mx = x1 + dx / 2, my = (y1 + y2) / 2;
  const len = Math.hypot(dx, y2 - y1);
  const cx = mx - (y2 - y1) / len * len * 0.18, cy = my + dx / len * len * 0.18;
  const pts = [];
  for (let i = 0; i <= n; i++) {
    const t = i / n;
    const x = (1 - t) ** 2 * x1 + 2 * (1 - t) * t * cx + t ** 2 * (x1 + dx);
    const y = (1 - t) ** 2 * y1 + 2 * (1 - t) * t * cy + t ** 2 * y2;
    pts.push([x, y]);
  }
  return pts;
}
const point = (p, props = {}) => ({ type: "Feature", geometry: { type: "Point", coordinates: [p.lon, p.lat] }, properties: { ...p, ...props } });
const fc = (features) => ({ type: "FeatureCollection", features });

// ---------- map layers ----------
map.on("load", () => {
  for (const id of ["corridors", "places", "institutions", "highlight-lines", "highlight-points"]) {
    map.addSource(id, { type: "geojson", data: fc([]) });
  }
  map.addLayer({ id: "corridors", type: "line", source: "corridors", layout: { "line-cap": "round" },
    paint: { "line-color": ["get", "color"], "line-opacity": 0.55, "line-width": ["interpolate", ["linear"], ["get", "value"], 0, 1.5, 50, 8] } });
  map.addLayer({ id: "institutions", type: "circle", source: "institutions",
    paint: { "circle-color": "#5b6770", "circle-opacity": 0.65, "circle-stroke-color": "#fff", "circle-stroke-width": 1,
      "circle-radius": ["interpolate", ["linear"], ["sqrt", ["get", "works"]], 0, 2.5, 30, 14] } });
  map.addLayer({ id: "places", type: "circle", source: "places",
    paint: { "circle-color": ["get", "color"], "circle-opacity": 0.55, "circle-stroke-color": ["get", "color"], "circle-stroke-width": 1.5,
      "circle-radius": ["interpolate", ["linear"], ["sqrt", ["get", "value"]], 0, 5, 10, 14, 40, 34] } });
  map.addLayer({ id: "place-labels", type: "symbol", source: "places",
    layout: { "text-field": ["get", "name"], "text-size": 12, "text-offset": [0, 1.4], "text-anchor": "top", "text-font": ["Noto Sans Regular"] },
    paint: { "text-color": "#1d2327", "text-halo-color": "#fff", "text-halo-width": 1.2 } });
  map.addLayer({ id: "highlight-lines", type: "line", source: "highlight-lines", paint: { "line-color": "#f59e0b", "line-width": 5, "line-opacity": 0.9 } });
  map.addLayer({ id: "highlight-points", type: "circle", source: "highlight-points",
    paint: { "circle-radius": 13, "circle-color": "rgba(0,0,0,0)", "circle-stroke-color": "#f59e0b", "circle-stroke-width": 4 } });

  for (const layer of ["places", "corridors", "institutions"]) {
    map.on("mouseenter", layer, () => (map.getCanvas().style.cursor = "pointer"));
    map.on("mouseleave", layer, () => (map.getCanvas().style.cursor = ""));
  }
  map.on("click", "places", (e) => placePopup(e.features[0].properties, e.lngLat));
  map.on("click", "corridors", (e) => corridorPopup(e.features[0].properties, e.lngLat));
  map.on("click", "institutions", (e) => {
    const p = e.features[0].properties;
    new maplibregl.Popup().setLngLat(e.lngLat).setHTML(`<div class="popup"><h4>${esc(p.name)}</h4><div class="meta">${p.works} works in window</div></div>`).addTo(map);
  });
  map.fitBounds([[-125, 18], [120, 56]], { padding: 20, duration: 0 });
  map.on("moveend", refresh);
  boot();
});

async function boot() {
  const meta = await (await fetch("/api/meta")).json();
  state.places = meta.places;
  state.start = meta.default_window.start;
  state.end = meta.default_window.end;
  $("start").value = state.start;
  $("end").value = state.end;
  $("layers").innerHTML = meta.layers.map((l) => `<button type="button" data-layer="${l}" aria-pressed="${l === state.layer}">${l}</button>`).join("");
  $("layers").onclick = (e) => {
    const l = e.target.dataset.layer;
    if (!l) return;
    state.layer = l;
    for (const b of $("layers").children) b.setAttribute("aria-pressed", b.dataset.layer === l);
    refresh();
  };
  $("topic").innerHTML = meta.topics.map((t) => {
    const depth = t.topic_id === "topic:*" ? 0 : t.topic_id.split(".").length;
    return `<option value="${esc(t.topic_id)}">${"  ".repeat(depth)}${esc(t.label)}</option>`;
  }).join("");
  $("topic").onchange = () => { state.topic = $("topic").value; refresh(); };
  $("start").onchange = () => { state.start = $("start").value; refresh(); };
  $("end").onchange = () => { state.end = $("end").value; refresh(); };
  refresh();
}

function viewParams() {
  const b = map.getBounds();
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const bbox = [clamp(b.getWest(), -180, 180), clamp(b.getSouth(), -85, 85), clamp(b.getEast(), -180, 180), clamp(b.getNorth(), -85, 85)];
  return new URLSearchParams({ layer: state.layer, topic: state.topic, start: state.start, end: state.end, zoom: map.getZoom().toFixed(2), bbox: bbox.map((v) => v.toFixed(3)).join(",") });
}

let refreshToken = 0;
async function refresh() {
  if (!state.start) return;
  const token = ++refreshToken;
  const params = viewParams();
  const [mapData, cardData] = await Promise.all([
    fetch(`/api/map?${params}`).then((r) => r.json()),
    fetch(`/api/cards?${params}`).then((r) => r.json()),
  ]);
  if (token !== refreshToken) return;
  const color = LAYER_COLORS[state.layer];
  map.getSource("places").setData(fc(mapData.places.map((p) => point(p, { color }))));
  map.getSource("corridors").setData(fc(mapData.corridors.map((c) => ({
    type: "Feature", geometry: { type: "LineString", coordinates: arc(c.a, c.b) },
    properties: { corridor_id: c.corridor_id, value: c.value, color, a: c.a.name, b: c.b.name, a_id: c.a.place_id, b_id: c.b.place_id, directions: JSON.stringify(c.directions) },
  }))));
  map.getSource("institutions").setData(fc(mapData.institutions.map((i) => point(i))));
  const metric = mapData.places[0]?.metric;
  $("legend").innerHTML = `<b>${esc(state.layer)}</b> · ${esc(mapData.level)} level<br>` +
    (metric ? `circle area: ${esc(metric)} (fractional) in window<br>` : "") +
    (mapData.corridors.length ? `arcs: ${mapData.corridors.length} corridors with flows<br>` : "") +
    (mapData.institutions.length ? `grey points: ${mapData.institutions.length} institutions` : "");
  state.cards = cardData.cards;
  renderStream();
}

// ---------- card stream ----------
function sparkline(series) {
  const w = 160, h = 36, n = series.length;
  if (!n) return "";
  const max = Math.max(1e-9, ...series.map((p) => p.value ?? 0));
  const x = (i) => (n === 1 ? w / 2 : (i / (n - 1)) * (w - 4) + 2);
  const y = (v) => h - 3 - (v / max) * (h - 8);
  // Weeks no ingest job covered (value null) break the line instead of reading as zero.
  let line = "", pen = "M";
  series.forEach((p, i) => {
    if (p.value == null) { pen = "M"; return; }
    line += `${pen}${x(i).toFixed(1)},${y(p.value).toFixed(1)}`;
    pen = "L";
  });
  const gaps = series.map((p, i) => (p.gap ? `<rect x="${(x(i) - 3).toFixed(1)}" y="0" width="6" height="${h}" fill="#fdf0dc"/>`
    : p.value == null ? `<line x1="${x(i).toFixed(1)}" x2="${x(i).toFixed(1)}" y1="${h - 6}" y2="${h}" stroke="#c9ccc8" stroke-width="1.5"><title>${p.period}: not ingested</title></line>` : "")).join("");
  const dots = series.filter((p) => p.value != null).map((p) => {
    const i = series.indexOf(p);
    return `<circle cx="${x(i).toFixed(1)}" cy="${y(p.value).toFixed(1)}" r="1.8" fill="currentColor"><title>${p.period}: ${fmt(p.value)}${p.gap ? " (source gap)" : ""}</title></circle>`;
  }).join("");
  return `<svg class="spark" viewBox="0 0 ${w} ${h}" style="color:${LAYER_COLORS[state.layer]}" role="img" aria-label="weekly series">${gaps}<path d="${line}" fill="none" stroke="currentColor" stroke-width="1.6"/>${dots}</svg>`;
}

function evidenceHtml(evidence) {
  if (!evidence?.length) return "";
  const ok = evidence.filter((e) => e.verified).length;
  return `<details><summary>Evidence: ${ok}/${evidence.length} verified</summary>${evidence.map((e) =>
    `<blockquote>${e.verified ? '<span class="badge ok">verified</span>' : '<span class="badge bad">unverified</span>'} ${esc(e.quote)}<div class="meta">${esc(e.claim || "")} — ${esc(e.source_ref)}</div></blockquote>`).join("")}</details>`;
}

function cardHtml(c) {
  const placeNames = (c.places || []).map((p) => p.name).join(" · ");
  if (c.kind === "metric") {
    const dirs = c.directions ? `<div class="dirs">${Object.entries(c.directions).map(([k, v]) => `${esc(k)}: ${fmt(v)}`).join(" · ")}</div>` : "";
    return `<div class="kind">metric ${c.gap ? '<span class="badge gap">source gap in window</span>' : ""}</div>
      <h3>${esc(c.title)}</h3>
      <div class="row"><div class="big">${fmt(c.value)}<span class="unit">${esc(c.unit || "")}</span></div>${sparkline(c.series)}</div>${dirs}`;
  }
  if (c.kind === "market") {
    return `<div class="kind">prediction market · ${esc(c.producer)}</div><h3>${esc(c.title)}</h3>
      <div class="row"><div class="big">${Math.round(c.value * 100)}%<span class="unit">${esc(c.outcome)}, last</span></div>${sparkline(c.series)}</div>
      <div class="meta">${esc(placeNames)} · <a href="${esc(c.url)}" target="_blank" rel="noopener">market</a></div>`;
  }
  if (c.kind === "instrument") {
    const rows = c.stages.map((st) => `<li${st.in_window ? ' class="hit"' : ""}><span>${esc(st.date)}</span> ${esc(st.stage.replace("_", " "))}${st.url ? ` <a href="${esc(st.url)}" target="_blank" rel="noopener">doc</a>` : ""}</li>`).join("");
    return `<div class="kind">instrument · ${esc(c.producer)}</div><h3>${esc(c.title)}</h3>
      <div class="meta">${esc(placeNames)}</div><ol class="stages">${rows}</ol>`;
  }
  const badges = [
    c.visibility === "private" ? '<span class="badge private">private</span>' : "",
    c.staleness > 0 ? `<span class="badge stale">${c.staleness} new events since</span>` : "",
    c.status === "streaming" ? '<span class="badge">streaming…</span>' : "",
  ].join("");
  const attrs = c.attrs || {};
  const link = attrs.url ? ` · <a href="${esc(attrs.url)}" target="_blank" rel="noopener">source</a>` : "";
  const why = attrs.reason || attrs.why_it_matters || attrs.summary || "";
  const body = c.body ? `<div class="body">${esc(c.body)}</div>` : why ? `<div class="body">${esc(why)}</div>` : "";
  const actions = c.kind === "dig" && c.status !== "streaming"
    ? `<div class="actions"><button class="action" data-act="refresh">Refresh</button>${c.session_id ? '<button class="action" data-act="resume">Resume session</button>' : ""}${c.body_path ? '<button class="action" data-act="export">Export draft</button>' : ""}</div>` : "";
  return `<div class="kind">${esc(c.kind)} · ${esc(c.producer || "")} ${badges}</div>
    <h3>${esc(c.question || c.title)}</h3>
    <div class="meta">${esc(placeNames)}${c.window_start ? ` · ${esc(c.window_start)} – ${esc(c.window_end)}` : ""}${c.as_of ? ` · as of ${esc(String(c.as_of).slice(0, 16))}` : ""}${link}</div>
    ${body}${evidenceHtml(c.evidence)}${actions}`;
}

function renderStream() {
  const all = [...state.digs, ...state.cards.filter((c) => !state.digs.some((d) => d.card_id === c.card_id))];
  const metrics = all.filter((c) => c.kind === "metric").length;
  $("stream-head").textContent = `${metrics} metric cards · ${all.length - metrics} other cards in view`;
  all.sort((a, b) => (a.kind === "metric" ? 0 : 1) - (b.kind === "metric" ? 0 : 1));
  if (!all.length) {
    $("stream").innerHTML = `<div class="empty">Nothing on this layer in view. Click a place or an arc to dig.</div>`;
    return;
  }
  $("stream").innerHTML = "";
  for (const c of all) {
    const el = document.createElement("article");
    el.className = "card" + (c.status === "streaming" ? " streaming" : "");
    el.innerHTML = cardHtml(c);
    el.onmouseenter = () => highlight(c);
    el.onmouseleave = () => highlight(null);
    el.onclick = (e) => {
      const act = e.target.dataset?.act;
      if (act === "refresh") dig(c.trigger || triggerFromCard(c), { refresh: c.card_id });
      else if (act === "resume") dig(c.trigger || triggerFromCard(c), { resume: c.card_id });
      else if (act === "export") exportCard(c);
    };
    $("stream").appendChild(el);
  }
}

function highlight(card) {
  if (!map.getSource("highlight-points")) return;
  if (!card) {
    map.getSource("highlight-points").setData(fc([]));
    map.getSource("highlight-lines").setData(fc([]));
    return;
  }
  const places = (card.places || []).filter((p) => p.lat != null);
  map.getSource("highlight-points").setData(fc(places.map((p) => point(p))));
  const o = places.find((p) => p.role === "origin" || p.role === "issuer");
  const d = places.find((p) => p.role === "destination" || p.role === "target");
  const lines = o && d ? [{ type: "Feature", geometry: { type: "LineString", coordinates: arc(o, d) }, properties: {} }] : [];
  if (card.bbox) {
    const [w, s, e, n] = card.bbox;
    lines.push({ type: "Feature", geometry: { type: "LineString", coordinates: [[w, s], [e, s], [e, n], [w, n], [w, s]] }, properties: {} });
  }
  map.getSource("highlight-lines").setData(fc(lines));
}

// ---------- dig ----------
function digForm(title, meta, trigger) {
  const id = "q" + Math.random().toString(36).slice(2);
  const html = `<div class="popup"><h4>${esc(title)}</h4><div class="meta">${esc(meta)}</div>
    <textarea id="${id}" rows="3" placeholder="Question (optional): what is happening here on the ${esc(state.layer)} layer?"></textarea>
    <div class="actions"><button class="action" id="${id}-go">Dig</button></div></div>`;
  return { html, bind: (popup) => {
    document.getElementById(`${id}-go`).onclick = () => {
      trigger.question = document.getElementById(id).value.trim();
      popup.remove();
      dig(trigger);
    };
  } };
}

function baseTrigger(extra) {
  return { layer: state.layer, topic: state.topic, start: state.start, end: state.end, question: "", ...extra };
}

function placePopup(p, lngLat) {
  const f = digForm(p.name, `${p.level} · ${state.layer}: ${fmt(Number(p.value))} in window`, baseTrigger({ places: [p.place_id] }));
  const popup = new maplibregl.Popup({ maxWidth: "280px" }).setLngLat(lngLat).setHTML(f.html).addTo(map);
  f.bind(popup);
}

function corridorPopup(c, lngLat) {
  const dirs = Object.entries(JSON.parse(c.directions || "{}")).map(([k, v]) => `${k.split(">").map((id) => state.places.find((p) => p.place_id === id)?.name || id).join(" → ")}: ${fmt(v)}`).join("; ");
  const f = digForm(`${c.a} ↔ ${c.b}`, dirs, baseTrigger({ places: [c.a_id, c.b_id], corridor: c.corridor_id }));
  const popup = new maplibregl.Popup({ maxWidth: "300px" }).setLngLat(lngLat).setHTML(f.html).addTo(map);
  f.bind(popup);
}

function triggerFromCard(c) {
  return baseTrigger({ places: (c.places || []).map((p) => p.place_id), question: c.question || "", bbox: c.bbox });
}

// Box mode: drag a rectangle to dig into a region.
let boxMode = false;
$("box-mode").onclick = () => {
  boxMode = !boxMode;
  $("box-mode").setAttribute("aria-pressed", boxMode);
  boxMode ? map.dragPan.disable() : map.dragPan.enable();
};
let boxStart = null, boxEl = null;
map.getCanvasContainer().addEventListener("mousedown", (e) => {
  if (!boxMode) return;
  const r = map.getCanvasContainer().getBoundingClientRect();
  boxStart = [e.clientX - r.left, e.clientY - r.top];
  boxEl = document.createElement("div");
  boxEl.className = "box-rect";
  map.getCanvasContainer().appendChild(boxEl);
});
window.addEventListener("mousemove", (e) => {
  if (!boxStart) return;
  const r = map.getCanvasContainer().getBoundingClientRect();
  const [x, y] = [e.clientX - r.left, e.clientY - r.top];
  Object.assign(boxEl.style, { left: Math.min(x, boxStart[0]) + "px", top: Math.min(y, boxStart[1]) + "px", width: Math.abs(x - boxStart[0]) + "px", height: Math.abs(y - boxStart[1]) + "px" });
});
window.addEventListener("mouseup", (e) => {
  if (!boxStart) return;
  const r = map.getCanvasContainer().getBoundingClientRect();
  const end = [e.clientX - r.left, e.clientY - r.top];
  const a = map.unproject(boxStart), b = map.unproject(end);
  boxEl.remove();
  boxStart = null;
  const bbox = [Math.min(a.lng, b.lng), Math.min(a.lat, b.lat), Math.max(a.lng, b.lng), Math.max(a.lat, b.lat)].map((v) => +v.toFixed(3));
  const inside = state.places.filter((p) => p.lat >= bbox[1] && p.lat <= bbox[3] && p.lon >= bbox[0] && p.lon <= bbox[2] && p.level === "hub");
  $("box-mode").click();
  if (!inside.length) { alert("The box contains no hub."); return; }
  const f = digForm("Boxed region", inside.map((p) => p.name).join(", "), baseTrigger({ places: inside.map((p) => p.place_id), bbox }));
  const popup = new maplibregl.Popup({ maxWidth: "280px" }).setLngLat([(bbox[0] + bbox[2]) / 2, bbox[3]]).setHTML(f.html).addTo(map);
  f.bind(popup);
});

async function dig(trigger, opts = {}) {
  if (!opts.refresh && !opts.resume) {
    const prior = await fetch("/api/dig/lookup", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(trigger) }).then((r) => r.json());
    if (prior.cards?.length) {
      for (const c of prior.cards) {
        c.trigger = trigger;
        state.digs = [c, ...state.digs.filter((d) => d.card_id !== c.card_id)];
      }
      renderStream();
      $("stream").scrollTop = 0;
      return;
    }
  }
  const pending = { card_id: "pending-" + Date.now(), kind: "dig", status: "streaming", producer: "dig", question: trigger.question || "Dig", body: "", places: (trigger.places || []).map((id) => ({ ...state.places.find((p) => p.place_id === id), role: "subject" })), bbox: trigger.bbox, trigger };
  state.digs = [pending, ...state.digs];
  renderStream();
  $("stream").scrollTop = 0;
  const resp = await fetch("/api/dig", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ trigger, ...opts }) });
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      const ev = (chunk.match(/^event: (.*)$/m) || [])[1];
      const data = JSON.parse((chunk.match(/^data: (.*)$/m) || [, "null"])[1]);
      if (ev === "progress") { pending.body = data.text; }
      else if (ev === "card") { Object.assign(pending, data, { trigger }); pending.card_id = data.card_id; }
      else if (ev === "error") { pending.status = "failed"; pending.body = "Error: " + data.message; }
      renderStream();
    }
  }
  if (pending.status === "streaming") pending.status = "done";
  renderStream();
}

async function exportCard(c) {
  if (!confirm("Write this card as a draft into the vault's 🧠Encounters folder?")) return;
  const r = await fetch("/api/export", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ card_id: c.card_id }) }).then((r) => r.json());
  alert(r.path ? `Draft written: ${r.path}` : `Export failed: ${r.error}`);
}
