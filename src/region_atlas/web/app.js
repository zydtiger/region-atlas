"use strict";

const LAYER_COLORS = {
  research: "#1f6feb", capital: "#b5651d", talent: "#2e8b57", policy: "#8e44ad", opinion: "#c0392b",
};
const DEFAULT_LAYER_COLOR = "#4b5563";
const state = {
  layer: "research", topic: "topic:*", bloc: "", start: null, end: null, places: [], cards: [], digs: [],
  layerDefs: {}, metricLabels: {},
  windows: {}, touched: false, unplaced: 0, unplacedOpen: false, unplacedQuery: "",
  sessionsOpen: false, sessionsQuery: "", sessions: [],
  viewsOpen: false, viewsQuery: "", views: [], previews: new Set(), streamFilter: "all",
  open: new Set(), closed: new Set(),
  focus: null, // { ids, label, corridor? }: the clicked place or corridor the stream is narrowed to
  profile: null, // { key, data } for a focused place
  drill: {}, // events behind a number, by key: { scope, period, data, loading }
  agent: "profile:deep",
  agentOptions: [{ value: "profile:deep", label: "Auto · deep (fallback chain)", short: "Auto · deep", group: "Profiles" }],
  offline: false,
};
const FOCUS_COLOR = "#0b57d0";
const METRIC_LABELS = { papers: "papers", round_usd: "USD raised in company rounds (funds and vehicles excluded)" };
const layerDef = (l) => state.layerDefs[l] || {};
const layerColor = (l) => layerDef(l).color || LAYER_COLORS[l] || DEFAULT_LAYER_COLOR;
const layerLabel = (l) => layerDef(l).label || l;
const metricLabel = (m) => state.metricLabels[m] || METRIC_LABELS[m] || String(m || "").replaceAll("_", " ");
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
// Circle radius and arc width scale with the value relative to the largest one in the view.
const R_MIN = 4, R_MAX = 30, ARC_MIN = 1.5, ARC_MAX = 8;
const radiusFor = (r) => R_MIN + (R_MAX - R_MIN) * r;
// Large numbers take the largest of k, M, B, T that keeps them at 1 or more: 109.4B, not 109444.2M.
// [threshold, divisor, suffix]; thousands start at 10k so small counts stay exact.
const SCALES = [[1e12, 1e12, "T"], [1e9, 1e9, "B"], [1e6, 1e6, "M"], [1e4, 1e3, "k"]];
const fmt = (v) => {
  const scale = SCALES.find(([t]) => Math.abs(v) >= t);
  if (scale) {
    const x = v / scale[1];
    return (Math.abs(x) >= 100 || scale[2] === "k" ? x.toFixed(0) : x.toFixed(1).replace(/\.0$/, "")) + scale[2];
  }
  return Number.isInteger(v) ? String(v) : v.toFixed(1);
};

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
  for (const id of ["corridors", "places", "institutions", "highlight-lines", "highlight-points", "focus-lines", "focus-points"]) {
    map.addSource(id, { type: "geojson", data: fc([]) });
  }
  map.addLayer({ id: "corridors", type: "line", source: "corridors", layout: { "line-cap": "round" },
    paint: { "line-color": ["get", "color"], "line-opacity": 0.55, "line-width": ["interpolate", ["linear"], ["get", "w"], 0, ARC_MIN, 1, ARC_MAX] } });
  map.addLayer({ id: "institutions", type: "circle", source: "institutions",
    paint: { "circle-color": "#5b6770", "circle-opacity": 0.65, "circle-stroke-color": "#fff", "circle-stroke-width": 1,
      "circle-radius": ["interpolate", ["linear"], ["sqrt", ["get", "works"]], 0, 2.5, 30, 14] } });
  map.addLayer({ id: "places", type: "circle", source: "places",
    paint: { "circle-color": ["get", "color"], "circle-opacity": 0.55,
      "circle-stroke-color": ["case", ["get", "in_bloc"], "#1d2327", ["get", "color"]],
      "circle-stroke-width": ["case", ["get", "in_bloc"], 3.5, 1.5],
      "circle-radius": ["interpolate", ["linear"], ["get", "r"], 0, R_MIN, 1, R_MAX] } });
  map.addLayer({ id: "place-labels", type: "symbol", source: "places",
    layout: { "text-field": ["get", "name"], "text-size": 12, "text-offset": [0, 1.4], "text-anchor": "top", "text-font": ["Noto Sans Regular"] },
    paint: { "text-color": "#1d2327", "text-halo-color": "#fff", "text-halo-width": 1.2 } });
  map.addLayer({ id: "highlight-lines", type: "line", source: "highlight-lines", paint: { "line-color": "#f59e0b", "line-width": 5, "line-opacity": 0.9 } });
  map.addLayer({ id: "highlight-points", type: "circle", source: "highlight-points",
    paint: { "circle-radius": 13, "circle-color": "rgba(0,0,0,0)", "circle-stroke-color": "#f59e0b", "circle-stroke-width": 4 } });
  // The selection persists (blue, double ring) and is distinct from the amber hover highlight.
  map.addLayer({ id: "focus-lines", type: "line", source: "focus-lines", layout: { "line-cap": "round" },
    paint: { "line-color": FOCUS_COLOR, "line-width": 4, "line-dasharray": [2, 1.2] } });
  map.addLayer({ id: "focus-points", type: "circle", source: "focus-points",
    paint: { "circle-radius": ["+", ["get", "radius"], 5], "circle-color": "rgba(0,0,0,0)", "circle-stroke-color": FOCUS_COLOR, "circle-stroke-width": 2.5 } });

  for (const layer of ["places", "corridors", "institutions"]) {
    map.on("mouseenter", layer, () => (map.getCanvas().style.cursor = "pointer"));
    map.on("mouseleave", layer, () => (map.getCanvas().style.cursor = ""));
  }
  map.on("click", "places", (e) => placePopup(e.features[0].properties, e.lngLat));
  // A click on empty map clears the selection.
  map.on("click", (e) => {
    const hit = map.queryRenderedFeatures(e.point, { layers: ["places", "corridors", "institutions"] });
    if (!hit.length && state.focus) clearFocus();
  });
  map.on("click", "corridors", (e) => corridorPopup(e.features[0].properties, e.lngLat));
  map.on("click", "institutions", (e) => {
    const p = e.features[0].properties;
    new maplibregl.Popup().setLngLat(e.lngLat).setHTML(`<div class="popup"><h4>${esc(p.name)}</h4><div class="meta">${p.works} works in window</div></div>`).addTo(map);
  });
  const saved = readHash();
  if (saved.c) map.jumpTo({ center: [saved.c[0], saved.c[1]], zoom: saved.c[2] });
  else map.fitBounds([[-125, 18], [120, 56]], { padding: 20, duration: 0 });
  map.on("moveend", refresh);
  boot(saved);
});

function agentOptionsHtml(selected, compact = false) {
  const opts = state.agentOptions || [];
  const sel = opts.some((o) => o.value === selected) ? selected : state.agent;
  const groups = { Profiles: [], Models: [] };
  for (const o of opts) (groups[o.group] || groups.Models).push(o);
  const render = (list) => list.map((o) =>
    `<option value="${esc(o.value)}"${o.value === sel ? " selected" : ""}>${esc(compact ? (o.short || o.label) : o.label)}</option>`
  ).join("");
  let out = "";
  if (groups.Profiles.length) out += `<optgroup label="Auto fallback">${render(groups.Profiles)}</optgroup>`;
  if (groups.Models.length) out += `<optgroup label="Pin model">${render(groups.Models)}</optgroup>`;
  return out || `<option value="${esc(sel)}" selected>${esc(sel)}</option>`;
}

async function boot(saved) {
  const meta = await (await fetch("/api/meta")).json();
  state.places = meta.places;
  state.layerDefs = meta.layer_defs || {};
  state.metricLabels = { ...METRIC_LABELS, ...(meta.metric_labels || {}) };
  state.windows = meta.layer_windows;
  state.vault = meta.vault;
  if (meta.agents?.options?.length) {
    state.agentOptions = meta.agents.options;
    state.agent = meta.agents.default || "profile:deep";
  }
  if ($("agent")) {
    $("agent").innerHTML = agentOptionsHtml(state.agent, true);
    $("agent").onchange = () => { state.agent = $("agent").value; };
  }
  $("vault").textContent = meta.vault ? "notes vault attached" : "no notes vault";
  $("vault").className = "vault " + (meta.vault ? "on" : "off");
  $("vault").title = meta.vault ? "Dig sessions can read your notes (read-only)." : "serve was started without --vault: dig sessions cannot read your notes.";
  $("bloc").innerHTML = `<option value="">none</option>` + meta.blocs.map((b) => `<option value="${esc(b.place_id)}">${esc(b.name)}</option>`).join("");
  $("bloc").onchange = () => { state.bloc = $("bloc").value; refresh(); };
  $("layers").innerHTML = meta.layers.map((l) => `<button type="button" data-layer="${esc(l)}" style="--layer-color:${esc(layerColor(l))}">${esc(layerLabel(l))}</button>`).join("");
  $("layers").onclick = (e) => {
    const l = e.target.dataset.layer;
    if (!l) return;
    setLayer(l);
    refresh();
  };
  $("topic").innerHTML = meta.topics.map((t) => {
    const depth = t.topic_id === "topic:*" ? 0 : t.topic_id.split(".").length;
    return `<option value="${esc(t.topic_id)}">${"  ".repeat(depth)}${esc(t.label)}</option>`;
  }).join("");
  $("topic").onchange = () => { state.topic = $("topic").value; refresh(); };
  $("start").onchange = () => { state.start = $("start").value; state.touched = true; refresh(); };
  $("end").onchange = () => { state.end = $("end").value; state.touched = true; refresh(); };
  $("presets").onclick = (e) => {
    const preset = e.target.dataset.preset;
    if (!preset) return;
    const w = state.windows[state.layer];
    if (preset === "all") {
      if (!w.first) return;
      setWindow({ start: w.first, end: w.last });
    } else {
      const end = new Date(w.end + "T00:00:00Z");
      const start = new Date(end);
      start.setUTCDate(start.getUTCDate() - { "4w": 28, "12w": 84, "1y": 365 }[preset] + 1);
      setWindow({ start: isoDay(start), end: w.end });
    }
    state.touched = true;
    refresh();
  };
  $("sessions-toggle").onclick = openSessions;
  $("views-toggle").onclick = async () => {
    state.viewsOpen = true;
    state.sessionsOpen = state.unplacedOpen = false;
    await loadViews();
    renderStream();
  };
  // Restore the view from the URL: layer, topic, bloc, window, focus.
  const defaultLayer = meta.layers.includes(state.layer) ? state.layer : (meta.layers[0] || state.layer);
  setLayer(meta.layers.includes(saved.layer) ? saved.layer : defaultLayer);
  if (meta.topics.some((t) => t.topic_id === saved.topic)) state.topic = $("topic").value = saved.topic;
  if (meta.blocs.some((b) => b.place_id === saved.bloc)) state.bloc = $("bloc").value = saved.bloc;
  if (saved.start && saved.end) { setWindow({ start: saved.start, end: saved.end }); state.touched = true; }
  if (saved.focus) {
    const ids = saved.focus.filter((id) => state.places.some((p) => p.place_id === id));
    if (ids.length) state.focus = { ids, label: focusLabel(ids, saved.corridor), corridor: saved.corridor || null };
  }
  refresh();
}

const isoDay = (d) => d.toISOString().slice(0, 10);
const placeName = (id) => state.places.find((p) => p.place_id === id)?.name || id;
const focusLabel = (ids, corridor) => ids.map(placeName).join(corridor ? " ↔ " : " · ");

function setLayer(l) {
  state.layer = l;
  // Until the user picks dates, each layer opens on the window that fits its data.
  if (!state.touched) setWindow(state.windows[l]);
  state.unplacedOpen = false;
  for (const b of $("layers").children) b.setAttribute("aria-pressed", b.dataset.layer === l);
}

// ---------- URL state ----------
function readHash() {
  const h = new URLSearchParams(location.hash.slice(1));
  const c = (h.get("c") || "").split(",").map(Number);
  return {
    layer: h.get("layer"), topic: h.get("topic"), bloc: h.get("bloc"), start: h.get("start"), end: h.get("end"),
    c: c.length === 3 && c.every(Number.isFinite) ? c : null,
    focus: h.get("focus") ? h.get("focus").split(",") : null, corridor: h.get("corridor"),
  };
}

function writeHash() {
  const c = map.getCenter();
  const h = new URLSearchParams({ layer: state.layer, topic: state.topic });
  if (state.bloc) h.set("bloc", state.bloc);
  if (state.touched) { h.set("start", state.start); h.set("end", state.end); }
  h.set("c", [c.lng.toFixed(3), c.lat.toFixed(3), map.getZoom().toFixed(2)].join(","));
  if (state.focus) {
    h.set("focus", state.focus.ids.join(","));
    if (state.focus.corridor) h.set("corridor", state.focus.corridor);
  }
  history.replaceState(null, "", "#" + h.toString());
}

function setWindow(w) {
  state.start = w.start;
  state.end = w.end;
  $("start").value = state.start;
  $("end").value = state.end;
}

function viewParams() {
  const b = map.getBounds();
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  // Panned across the antimeridian, MapLibre reports longitudes beyond ±180. Wrap them; a box
  // with west > east is one that crosses the antimeridian, which the server understands.
  const wrap = (v) => ((((v + 180) % 360) + 360) % 360) - 180;
  const [west, east] = b.getEast() - b.getWest() >= 360 ? [-180, 180] : [wrap(b.getWest()), wrap(b.getEast())];
  const bbox = [west, clamp(b.getSouth(), -85, 85), east, clamp(b.getNorth(), -85, 85)];
  return new URLSearchParams({ layer: state.layer, topic: state.topic, bloc: state.bloc, start: state.start, end: state.end, zoom: map.getZoom().toFixed(2), bbox: bbox.map((v) => v.toFixed(3)).join(",") });
}

let refreshToken = 0;
async function refresh() {
  if (!state.start) return;
  const token = ++refreshToken;
  const params = viewParams();
  $("stream-head").classList.add("loading");
  let mapData, cardData;
  try {
    [mapData, cardData] = await Promise.all([
      fetch(`/api/map?${params}`).then((r) => (r.ok ? r.json() : Promise.reject(r))),
      fetch(`/api/cards?${params}`).then((r) => (r.ok ? r.json() : Promise.reject(r))),
    ]);
  } catch (err) {
    // A stopped server must not leave the last view on screen looking current; the notice
    // stays until a refresh succeeds.
    if (token === refreshToken) { state.offline = true; $("stream-head").classList.remove("loading"); renderStream(); }
    return;
  }
  if (token !== refreshToken) return;
  state.offline = false;
  $("stream-head").classList.remove("loading");
  const color = layerColor(state.layer);
  const maxPlace = Math.max(0, ...mapData.places.map((p) => p.value));
  const maxArc = Math.max(0, ...mapData.corridors.map((c) => c.value));
  map.getSource("places").setData(fc(mapData.places.map((p) => point(p, { color, r: maxPlace ? Math.sqrt(p.value / maxPlace) : 0 }))));
  map.getSource("corridors").setData(fc(mapData.corridors.map((c) => ({
    type: "Feature", geometry: { type: "LineString", coordinates: arc(c.a, c.b) },
    properties: { corridor_id: c.corridor_id, value: c.value, w: maxArc ? c.value / maxArc : 0, color, a: c.a.name, b: c.b.name, a_id: c.a.place_id, b_id: c.b.place_id, directions: JSON.stringify(c.directions) },
  }))));
  map.getSource("institutions").setData(fc(mapData.institutions.map((i) => point(i))));
  state.mapPlaces = mapData.places;
  legend(mapData, maxPlace, maxArc);
  // The selection lasts while its places are drawn at this zoom level.
  if (state.focus && !state.focus.keep && !state.focus.ids.every((id) => mapData.places.some((p) => p.place_id === id))) {
    state.focus = null;
  }
  drawFocus();
  writeHash();
  state.cards = cardData.cards;
  state.unplaced = cardData.unplaced;
  for (const d of Object.values(state.drill)) d.data = null; // reload what is open, for the new view
  if (state.unplacedOpen) await loadUnplaced();
  if (state.sessionsOpen) await loadSessions();
  await loadProfile();
  renderStream();
}

// Two or three round reference values below the largest one.
function niceRefs(max, n) {
  if (!(max > 0)) return [];
  const out = [];
  for (const f of [1, 0.25, 0.05].slice(0, n)) {
    const v = max * f, k = 10 ** Math.floor(Math.log10(v)), m = v / k;
    const nice = (m >= 5 ? 5 : m >= 2 ? 2 : 1) * k;
    if (!out.includes(nice)) out.push(nice);
  }
  return out;
}

function legend(mapData, maxPlace, maxArc) {
  const metric = mapData.places[0]?.metric;
  const blocName = state.bloc ? $("bloc").selectedOptions[0].text : "";
  const color = layerColor(state.layer);
  const circles = metric ? niceRefs(maxPlace, 3) : [];
  const size = 2 * R_MAX + 4;
  const circleKey = circles.length ? `<div class="key"><svg width="${size}" height="${size}" aria-hidden="true">${circles.map((v) => {
    const r = radiusFor(Math.sqrt(v / maxPlace));
    return `<circle cx="${size / 2}" cy="${size - 2 - r}" r="${r}" fill="none" stroke="${color}" stroke-width="1.2"/>`;
  }).join("")}</svg><div>${circles.map((v) => `<div>${fmt(v)}</div>`).join("")}</div></div>` : "";
  const arcs = mapData.corridors.length ? niceRefs(maxArc, 2) : [];
  const arcKey = arcs.length ? `<div class="key arcs">${arcs.map((v) => `<span><svg width="36" height="10" aria-hidden="true"><line x1="2" x2="34" y1="5" y2="5" stroke="${color}" stroke-opacity="0.6" stroke-linecap="round" stroke-width="${ARC_MIN + (ARC_MAX - ARC_MIN) * v / maxArc}"/></svg>${fmt(v)}</span>`).join("")}</div>` : "";
  $("legend").innerHTML = `<b>${esc(layerLabel(state.layer))}</b> · ${esc(mapData.level)} level<br>` +
    (metric ? `circle area: ${esc(metricLabel(metric))} in window${circleKey}` : "") +
    (mapData.corridors.length ? `arcs: ${mapData.corridors.length} corridors, width by ${esc(metricLabel(mapData.corridors[0].metric))}${arcKey}` : "") +
    (blocName ? `dark ring: ${mapData.places.filter((p) => p.in_bloc).length} members of ${esc(blocName)} at this level<br>` : "") +
    (state.focus ? `<span style="color:${FOCUS_COLOR}">blue ring: selected</span><br>` : "") +
    (mapData.institutions.length ? `grey points: ${mapData.institutions.length} institutions` : "");
}

function drawFocus() {
  if (!map.getSource("focus-points")) return;
  const f = state.focus;
  const drawn = f ? f.ids.map((id) => (state.mapPlaces || []).find((p) => p.place_id === id) ||
    state.places.find((p) => p.place_id === id)).filter(Boolean) : [];
  const maxPlace = Math.max(0, ...(state.mapPlaces || []).map((p) => p.value));
  map.getSource("focus-points").setData(fc(drawn.map((p) => point(p, { radius: radiusFor(maxPlace ? Math.sqrt((p.value || 0) / maxPlace) : 0) }))));
  map.getSource("focus-lines").setData(fc(f?.corridor && drawn.length === 2
    ? [{ type: "Feature", geometry: { type: "LineString", coordinates: arc(drawn[0], drawn[1]) }, properties: {} }] : []));
}

// ---------- card stream ----------
const GRAIN_NAMES = { week: "weekly", month: "monthly", quarter: "quarterly", year: "yearly" };

function periodLabel(period, grain) {
  if (grain === "year") return period.slice(0, 4);
  if (grain === "quarter") return `${period.slice(0, 4)} Q${Math.floor((+period.slice(5, 7) - 1) / 3) + 1}`;
  if (grain === "month") return period.slice(0, 7);
  return period;
}

function periodEnd(period, grain) {
  const d = new Date(period + "T00:00:00Z");
  if (grain === "week") d.setUTCDate(d.getUTCDate() + 6);
  else { d.setUTCMonth(d.getUTCMonth() + { month: 1, quarter: 3, year: 12 }[grain]); d.setUTCDate(d.getUTCDate() - 1); }
  return isoDay(d);
}

// Points are buttons when `drillKey` is given: clicking one narrows the card's event list to it.
function sparkline(series, drillKey) {
  const w = 160, h = 36, n = series.length;
  if (!n) return "";
  const grain = series[0].grain || "week";
  const max = Math.max(1e-9, ...series.map((p) => p.value ?? 0));
  const x = (i) => (n === 1 ? w / 2 : (i / (n - 1)) * (w - 8) + 4);
  const y = (v) => h - 3 - (v / max) * (h - 8);
  // Periods no ingest job covered (value null) break the line instead of reading as zero.
  let line = "", pen = "M";
  series.forEach((p, i) => {
    if (p.value == null) { pen = "M"; return; }
    line += `${pen}${x(i).toFixed(1)},${y(p.value).toFixed(1)}`;
    pen = "L";
  });
  const gaps = series.map((p, i) => (p.gap ? `<rect x="${(x(i) - 3).toFixed(1)}" y="0" width="6" height="${h}" fill="#fdf0dc"/>`
    : p.value == null ? `<line x1="${x(i).toFixed(1)}" x2="${x(i).toFixed(1)}" y1="${h - 6}" y2="${h}" stroke="#c9ccc8" stroke-width="1.5"><title>${periodLabel(p.period, grain)}: not ingested</title></line>` : "")).join("");
  const selected = drillKey && state.drill[drillKey]?.period?.[0];
  const dots = series.map((p, i) => {
    if (p.value == null) return "";
    const tip = `<title>${periodLabel(p.period, grain)}: ${fmt(p.value)}${p.gap ? " (source gap)" : ""}${drillKey ? " · click for its events" : ""}</title>`;
    const sel = p.period === selected;
    const dot = `<circle cx="${x(i).toFixed(1)}" cy="${y(p.value).toFixed(1)}" r="${sel ? 3.2 : 1.8}" fill="${sel ? FOCUS_COLOR : "currentColor"}"/>`;
    // A wide invisible hit target per period, so a point is easy to click.
    const hit = drillKey ? `<rect class="hit" x="${(x(i) - Math.max(3, (w - 8) / n / 2)).toFixed(1)}" y="0" width="${Math.max(6, (w - 8) / n).toFixed(1)}" height="${h}" fill="transparent" data-period="${esc(p.period)}" data-grain="${esc(grain)}" data-drill="${esc(drillKey)}">${tip}</rect>` : `<g>${tip}</g>`;
    return dot + hit;
  }).join("");
  return `<div class="spark-wrap"><svg class="spark" viewBox="0 0 ${w} ${h}" style="color:${layerColor(state.layer)}" role="img" aria-label="${GRAIN_NAMES[grain]} series">${gaps}<path d="${line}" fill="none" stroke="currentColor" stroke-width="1.6"/>${dots}</svg>
    <div class="axis"><span>${esc(periodLabel(series[0].period, grain))}</span><span>${esc(GRAIN_NAMES[grain])}</span><span>${esc(periodLabel(series[n - 1].period, grain))}</span></div></div>`;
}

function changeHtml(c) {
  if (c.previous == null) return "";
  const days = Math.round((new Date(state.end) - new Date(state.start)) / 864e5) + 1;
  const title = `previous ${days} days: ${fmt(c.previous)}`;
  if (!c.previous) return c.value ? `<span class="change up" title="${esc(title)}">new vs previous window</span>` : "";
  const pct = Math.round(((c.value - c.previous) / c.previous) * 100);
  return `<span class="change ${pct > 0 ? "up" : pct < 0 ? "down" : ""}" title="${esc(title)}">${pct > 0 ? "▲" : pct < 0 ? "▼" : "="} ${Math.abs(pct)}% vs previous window</span>`;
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
    const key = `ev:${c.card_id}`;
    const scope = c.corridor_id ? { corridor: c.corridor_id } : { place: c.places[0].place_id };
    return `<div class="kind">metric ${c.gap ? '<span class="badge gap">source gap in window</span>' : ""}</div>
      <h3>${esc(c.title)}</h3>
      <div class="row"><div><div class="big">${fmt(c.value)}<span class="unit">${esc(c.unit || "")}</span></div>${changeHtml(c)}</div>${sparkline(c.series, key)}</div>${dirs}
      ${drillHtml(key, { ...scope, metric: c.metric }, "Events behind this number")}`;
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
  const viewLink = c.kind === "view" && /^\/views\/[a-z0-9][a-z0-9_-]{0,63}$/.test(c.pointer || "");
  const link = /^https?:\/\//i.test(attrs.url || "") ? ` · <a href="${esc(attrs.url)}" target="_blank" rel="noopener noreferrer">source</a>` : "";
  const why = attrs.reason || attrs.why_it_matters || attrs.summary || "";
  const failed = c.status === "failed" ? `<div class="step-error">${esc(c.error || "The session failed.")}</div>` : "";
  const body = c.body ? `<div class="body md">${renderMarkdown(c.body)}</div>` : why ? `<div class="body md">${renderMarkdown(why)}</div>` : "";
  const cardAgent = attrs.agent?.requested || state.agent;
  const actions = c.kind === "dig" && c.status !== "streaming"
    ? `<div class="actions"><select class="action agent-pick" aria-label="Model for refresh" title="Choose fallback profile or specific model for Refresh">${agentOptionsHtml(cardAgent, true)}</select><button class="action" data-act="refresh">Refresh</button>${c.body_path ? '<button class="action" data-act="export">Export draft</button>' : ""}</div>`
    : viewLink ? `<div class="actions">${[["Open interactive view", ""], ...(attrs.markdown_pointer ? [["Markdown", ".md"]] : []), ...(attrs.data_pointer ? [["JSON", ".json"]] : [])].map(([label, suffix]) =>
      `<a class="action" href="${esc(c.pointer + suffix)}" target="_blank" rel="noopener noreferrer">${label}</a>`).join("")}
      <button class="action" data-act="preview-view" aria-expanded="${state.previews.has(c.card_id)}">Inline preview</button></div>
      ${state.previews.has(c.card_id) ? `<iframe class="view-frame" data-card-id="${esc(c.card_id)}" title="${esc(c.title)}" src="${esc(c.pointer)}" sandbox="allow-scripts" loading="lazy"></iframe>` : ""}` : "";
  return `<div class="kind">${esc(c.kind)} · ${esc(c.producer || "")} ${badges}</div>
    <h3>${esc(c.question || c.title)}</h3>
    <div class="meta">${esc(placeNames)}${c.window_start ? ` · ${esc(c.window_start)} – ${esc(c.window_end)}` : ""}${c.as_of ? ` · as of ${esc(String(c.as_of).slice(0, 16))}` : ""}${link}</div>
    ${failed}${timelineHtml(c)}${body}${evidenceHtml(c.evidence)}${actions}`;
}

// ---------- dig timeline ----------
// One row per step: plain-language label, status, elapsed time; specifics collapsed. Failures
// and unverified quotations stay visible without expanding anything.
function timelineHtml(c) {
  const key = `tl:${c.card_id}`;
  const tl = c.timeline;
  if (!tl) {
    if (c.kind !== "dig" || !c.session_id) return "";
    if (state.open.has(key)) loadTimeline(c.card_id);
    return `<details class="timeline" data-key="${esc(key)}" data-load="${esc(c.card_id)}"${state.open.has(key) ? " open" : ""}><summary>Steps</summary><div class="meta">Loading…</div></details>`;
  }
  const live = c.status === "streaming";
  const tools = tl.steps.filter((s) => s.kind === "tool");
  const sum = tl.summary || {};
  const head = live
    ? `Working · ${tools.length} steps`
    : `${sum.steps ?? tools.length} steps${sum.seconds != null ? `, ${sum.seconds} s` : ""}`;
  const open = live ? !state.closed.has(key) : state.open.has(key);
  const problems = tl.steps.filter((s) => s.status === "failed" || s.detail?.warning);
  const visible = !open && problems.length
    ? `<div class="step-problems">${problems.map((s) => `<div class="${s.status === "failed" ? "step-error" : "step-warn"}">${esc(s.label)}${s.detail?.error ? `: ${esc(s.detail.error.slice(0, 160))}` : s.detail?.warning ? `: ${esc(s.detail.warning)}` : ""}</div>`).join("")}</div>` : "";
  return `<details class="timeline${live ? " live" : ""}" data-key="${esc(key)}"${open ? " open" : ""}>
      <summary>${esc(head)}${sum.failed ? ` · <span class="bad">${sum.failed} failed</span>` : ""}</summary>
      <ol class="steps">${tl.steps.map((st) => stepHtml(c, st)).join("")}</ol></details>${visible}`;
}

function stepHtml(c, st) {
  if (st.kind === "text") {
    return `<li class="narration md${st.status === "running" ? " typing" : ""}">${renderMarkdown(st.text)}</li>`;
  }
  if (st.kind === "note") {
    return `<li class="step ${esc(st.status)}"><div class="row1"><span class="icon"></span><span class="label">${esc(st.label)}</span></div></li>`;
  }
  const key = `st:${c.card_id}:${st.id}`;
  const time = st.seconds != null ? `<span class="time">${st.seconds < 0.1 ? "<0.1" : st.seconds} s</span>` : "";
  const err = st.detail?.error ? `<div class="step-error">${esc(st.detail.error.slice(0, 300))}</div>` : "";
  const warn = st.detail?.warning ? `<div class="step-warn">${esc(st.detail.warning)}${(st.detail.unverified || []).map((q) => `<div class="quote">“${esc(q)}”</div>`).join("")}</div>` : "";
  return `<li class="step ${esc(st.status)}"><details data-key="${esc(key)}"${state.open.has(key) ? " open" : ""}>
      <summary><span class="icon"></span><span class="label">${esc(st.label)}</span>${time}</summary>
      ${stepDetail(st.detail || {})}</details>${err}${warn}</li>`;
}

function stepDetail(d) {
  const rows = [];
  const add = (name, value) => rows.push(`<dt>${name}</dt><dd>${value}</dd>`);
  if (d.query) add("query", esc(d.query));
  if (d.results != null) add("results", esc(d.results));
  if (/^https?:\/\//i.test(d.url || "")) add("url", `<a href="${esc(d.url)}" target="_blank" rel="noopener noreferrer">${esc(d.url)}</a>`);
  if (d.path) add("path", esc(d.path));
  if (d.pattern) add("pattern", `<code>${esc(d.pattern)}</code>`);
  if (d.skill) add("skill", esc(d.skill));
  if (d.sql) add("sql", `<pre>${esc(d.sql)}</pre>`);
  if (d.rows != null) add("rows", esc(d.rows));
  if (d.command) add("command", `<pre>${esc(d.command)}</pre>`);
  if (d.excerpt) add("returned", `<pre class="excerpt">${esc(d.excerpt)}</pre>`);
  if (d.withheld) add("returned", `<span class="meta">${esc(d.withheld)}</span>`);
  return rows.length ? `<dl class="step-detail">${rows.join("")}</dl>` : `<div class="meta step-detail">No details.</div>`;
}

function findCard(cardId) {
  return [...state.digs, ...state.cards].find((c) => c.card_id === cardId);
}

// Remember what the user opened or closed. Clicks, not toggle events: re-rendering recreates the
// <details> elements, and their toggle events would read as user choices.
$("stream").addEventListener("click", (e) => {
  const summary = e.target.closest?.("summary");
  const el = summary?.parentElement;
  const key = el?.dataset?.key;
  if (!key) return;
  const opening = !el.open;
  if (opening) { state.open.add(key); state.closed.delete(key); } else { state.open.delete(key); state.closed.add(key); }
  if (opening && el.dataset.load) loadTimeline(el.dataset.load);
  if (opening && state.drill[key]) loadDrill(key);
}, true);

const loadingTimelines = new Set();
async function loadTimeline(cardId) {
  const card = findCard(cardId);
  if (!card || card.timeline || loadingTimelines.has(cardId)) return;
  loadingTimelines.add(cardId);
  try {
    const r = await fetch(`/api/timeline?card_id=${encodeURIComponent(cardId)}`);
    card.timeline = r.ok ? await r.json() : { steps: [], summary: { error: "No transcript for this card." } };
  } finally {
    loadingTimelines.delete(cardId);
  }
  scheduleRender();
}

let renderPending = false;
function scheduleRender() {
  if (renderPending) return;
  renderPending = true;
  // A timer, not requestAnimationFrame: a background tab still receives the dig's progress.
  setTimeout(() => { renderPending = false; renderStream(); }, 60);
}

// Cards without a place never reach the map; this list, with a text filter, is how they are found.
async function loadUnplaced() {
  const params = viewParams();
  params.set("q", state.unplacedQuery);
  const data = await (await fetch(`/api/unplaced?${params}`)).json();
  state.unplacedCards = data.cards;
  state.unplacedMatches = data.count;
}

// Every dig card, wherever its places are: the way back to an earlier conversation.
async function loadSessions() {
  const data = await (await fetch(`/api/sessions?q=${encodeURIComponent(state.sessionsQuery)}`)).json();
  state.sessions = data.cards;
}

async function openSessions() {
  state.viewsOpen = false;
  state.sessionsOpen = true;
  state.unplacedOpen = false;
  await loadSessions();
  renderStream();
}

async function loadViews() {
  const q = state.viewsQuery;
  const data = await (await fetch(`/api/views?q=${encodeURIComponent(q)}`)).json();
  if (q === state.viewsQuery) state.views = data.views;
}

function selectSession(c) {
  state.viewsOpen = false;
  state.streamFilter = "all";
  state.sessionsOpen = false;
  if (c.layer && c.layer !== state.layer) setLayer(c.layer);
  if (c.window_start && c.window_end) { setWindow({ start: c.window_start, end: c.window_end }); state.touched = true; }
  if (c.kind === "dig") state.digs = [c, ...state.digs.filter((d) => d.card_id !== c.card_id)];
  state.pinnedView = c.kind === "view" ? c : null;
  state.pinned = c.card_id; // the chosen session card leads the stream
  const pts = (c.places || []).filter((p) => p.lat != null);
  const hubs = pts.filter((p) => p.level === "hub");
  const shown = c.kind === "view" ? pts : hubs.length ? hubs : pts;
  state.focus = shown.length ? { ids: shown.map((p) => p.place_id), label: focusLabel(shown.map((p) => p.place_id)), corridor: null, keep: c.kind === "view" } : null;
  state.profile = null;
  if (!shown.length) { refresh(); return; }
  flyToPlaces(shown);
  drawFocus();
  renderStream();
  $("stream").scrollTop = 0;
}

function flyToPlaces(shown) {
  if (shown.length === 1) {
    map.flyTo({ center: [shown[0].lon, shown[0].lat], zoom: ["hub", "subnational"].includes(shown[0].level) ? 5 : 2, duration: 600 });
  } else {
    const lons = shown.map((p) => p.lon), lats = shown.map((p) => p.lat);
    map.fitBounds([[Math.min(...lons), Math.min(...lats)], [Math.max(...lons), Math.max(...lats)]], { padding: 60, maxZoom: 6, duration: 600 });
  }
}

window.addEventListener("message", (event) => {
  if (event.data?.type !== "region-atlas:focus") return;
  const frame = Array.from(document.querySelectorAll("#stream article:not([hidden]) iframe.view-frame"))
    .find((frame) => frame.contentWindow === event.source);
  if (!frame) return;
  const cardId = frame.dataset.cardId;
  const view = state.pinnedView?.card_id === cardId ? state.pinnedView : findCard(cardId);
  if (view?.kind !== "view") return;
  const { place_id, corridor_id } = event.data;
  let ids, corridor = null;
  if (typeof place_id === "string") ids = [place_id];
  else if (typeof corridor_id === "string" && corridor_id.startsWith("corridor:")) {
    ids = corridor_id.slice(9).split("~").sort();
    if (ids.length !== 2 || ids[0] === ids[1]) return;
    corridor = "corridor:" + ids.join("~");
  } else return;
  const pts = ids.map((id) => state.places.find((p) => p.place_id === id));
  if (pts.some((p) => !p) || (state.pinned === cardId && state.focus?.keep && state.focus.corridor === corridor && state.focus.ids.join("~") === ids.join("~"))) return;
  setFocus(ids, focusLabel(ids, corridor), corridor, view);
  flyToPlaces(pts);
});

// A clicked place keeps every card that names it or a place inside it; a clicked corridor keeps
// cards naming both ends. The map rings the selection until it is cleared.
async function setFocus(ids, label, corridor = null, pinnedView = null) {
  state.focus = { ids, label, corridor, keep: Boolean(pinnedView) };
  state.viewsOpen = false;
  state.pinnedView = pinnedView;
  state.pinned = pinnedView?.card_id ?? null;
  state.unplacedOpen = false;
  state.sessionsOpen = false;
  drawFocus();
  writeHash();
  renderStream();
  $("stream").scrollTop = 0;
  await loadProfile();
  renderStream();
}

function clearFocus() {
  state.focus = null;
  state.profile = null;
  drawFocus();
  writeHash();
  renderStream();
}

function inFocus(card) {
  if (!state.focus) return true;
  const ids = new Set((card.places || []).flatMap((p) =>
    state.places.find((q) => q.place_id === p.place_id)?.ancestors || [p.place_id]));
  return state.focus.ids.every((id) => ids.has(id));
}

// ---------- place profile ----------
async function loadProfile() {
  const f = state.focus;
  if (!f || f.corridor || f.ids.length !== 1) { state.profile = null; return; }
  const params = new URLSearchParams({ layer: state.layer, topic: state.topic, start: state.start, end: state.end, place: f.ids[0] });
  const key = params.toString();
  if (state.profile?.key === key) return;
  try {
    const r = await fetch(`/api/profile?${params}`);
    state.profile = r.ok ? { key, data: await r.json() } : null;
  } catch {
    state.profile = null;
  }
}

const pct = (v) => (v == null ? "" : `${Math.round(v * 100)}%`);

function profileHtml(data) {
  const usd = data.layer === "capital";
  // Rows draw on several sources; when one was not fully ingested for the previous window, a
  // missing "previous" value would be a guess, so none is shown.
  const unknown = data.previous_missing.length > 0;
  const unknownWhy = `not fully ingested for the previous window: ${data.previous_missing.join(", ")}`;
  const rank = (r) => {
    const key = `ev:profile:${r.entity_id}`;
    const prev = unknown ? `<span class="prev" title="${esc(unknownWhy)}">prev n/a</span>`
      : r.previous ? `<span class="prev" title="previous window">prev ${fmt(r.previous)}</span>` : `<span class="prev">new</span>`;
    const drill = state.open.has(key) ? drillHtml(key, { place: data.place_id, entity: r.entity_id }, `Events with ${r.name}`) : "";
    return `<li><button type="button" class="linkish name" data-open="${esc(key)}" title="Show the events behind this row">${esc(r.name)}</button>
      <span class="num">${usd && r.usd != null ? "$" + fmt(r.usd) : fmt(r.score)}</span>${prev}${drill}</li>`;
  };
  const groups = data.groups.map((g) => `<h4>${esc(g.label)}</h4>` +
    (g.rows.length ? `<ol class="ranks">${g.rows.map(rank).join("")}</ol>` : `<div class="meta">None in this window.</div>`)).join("");
  const topics = data.topics.length ? `<h4>Topics <span class="meta">share of the place's ${esc(data.layer)} events</span></h4><ol class="ranks">${data.topics.map((t) =>
    `<li><span class="name">${esc(t.label)}</span><span class="num">${pct(t.share)}</span><span class="prev"${unknown ? ` title="${esc(unknownWhy)}"` : ""}>${unknown ? "prev n/a" : t.previous_share != null ? `prev ${pct(t.previous_share)}` : "new"}</span></li>`).join("")}</ol>` : "";
  const counted = usd ? "issuers ranked by USD raised, people by their share of rounds" : "ranked by fractional share of events (an event's share splits evenly among its entities)";
  return `<div class="kind">profile · ${esc(data.layer)}</div><h3>${esc(placeName(data.place_id))}</h3>
    <div class="meta">${esc(data.window[0])} – ${esc(data.window[1])}; “prev” is ${esc(data.previous_window[0])} – ${esc(data.previous_window[1])}${unknown ? ` (${esc(unknownWhy)})` : ""}. ${esc(counted)}.</div>
    ${groups || `<div class="meta">No profile for the ${esc(data.layer)} layer.</div>`}${topics}`;
}

// ---------- events behind a number ----------
function drillHtml(key, scope, label) {
  const d = (state.drill[key] ||= { scope, period: null, data: null });
  d.scope = scope;
  const open = state.open.has(key);
  if (open && !d.data) loadDrill(key);
  let body = "";
  if (open) {
    const period = d.period ? `<div class="chip">${esc(periodLabel(d.period[0], d.period[2]))} only · <button type="button" class="linkish" data-drill-clear="${esc(key)}">whole window</button></div>` : "";
    body = period + (d.data ? eventsList(key, d.data) : `<div class="meta">Loading…</div>`);
  }
  return `<details class="drill" data-key="${esc(key)}"${open ? " open" : ""}><summary>${esc(label)}</summary>${body}</details>`;
}

function eventsList(key, data) {
  if (data.error) return `<div class="step-error">${esc(data.error)}</div>`;
  if (!data.events.length) return `<div class="meta">No events.</div>`;
  const rows = data.events.map((e) => {
    const title = e.source_url ? `<a href="${esc(e.source_url)}" target="_blank" rel="noopener noreferrer">${esc(e.title)}</a>` : esc(e.title);
    const amount = e.value_usd != null ? "$" + fmt(e.value_usd) : (e.value != null && e.currency ? `${fmt(e.value)} ${e.currency}` : "");
    const value = [amount, e.weight !== 1 ? `share ${e.weight}` : ""].filter(Boolean).join(" · ");
    return `<li><span class="date">${esc(e.time_precision === "year" ? e.date.slice(0, 4) : e.date)}</span><span class="title">${title}</span><span class="val">${esc(value)}</span></li>`;
  }).join("");
  const more = data.events.length < data.total ? `<button type="button" class="linkish" data-drill-more="${esc(key)}">Show more (${data.total - data.events.length} left)</button>` : "";
  // With an entity filter the place's share is not the entity's share, so no sum is shown.
  const sum = state.drill[key]?.scope.entity ? "" : ` · sum ${fmt(data.weight)}${data.usd != null ? ` · $${fmt(data.usd)}` : ""}`;
  return `<div class="meta">${data.total} events${sum}</div><ol class="events">${rows}</ol>${more}`;
}

async function loadDrill(key, more = false) {
  const d = state.drill[key];
  if (!d || d.loading) return;
  d.loading = true;
  const params = viewParams();
  for (const [k, v] of Object.entries(d.scope)) if (v) params.set(k, v);
  if (d.period) { params.set("from", d.period[0]); params.set("to", d.period[1]); }
  params.set("offset", more && d.data ? d.data.events.length : 0);
  try {
    const r = await fetch(`/api/events?${params}`);
    const data = await r.json();
    if (!r.ok) d.data = { total: 0, weight: 0, events: [], error: data.error };
    else d.data = more && d.data ? { ...data, events: [...d.data.events, ...data.events] } : data;
  } catch {
    d.data = { total: 0, weight: 0, events: [], error: "Server unreachable." };
  } finally {
    d.loading = false;
  }
  scheduleRender();
}

// Sparkline points, "whole window", "show more", and profile rows.
$("stream").addEventListener("click", (e) => {
  const t = e.target.closest?.("[data-period], [data-drill-clear], [data-drill-more], [data-open]");
  if (!t) return;
  e.stopPropagation();
  if (t.dataset.period) {
    const d = state.drill[t.dataset.drill];
    if (!d) return;
    const same = d.period?.[0] === t.dataset.period;
    d.period = same ? null : [t.dataset.period, periodEnd(t.dataset.period, t.dataset.grain), t.dataset.grain];
    d.data = null;
    state.open.add(t.dataset.drill);
  } else if (t.dataset.drillClear) {
    state.drill[t.dataset.drillClear].period = null;
    state.drill[t.dataset.drillClear].data = null;
  } else if (t.dataset.drillMore) {
    loadDrill(t.dataset.drillMore, true);
    return;
  } else if (t.dataset.open) {
    const key = t.dataset.open;
    if (state.open.has(key)) state.open.delete(key); else state.open.add(key);
  }
  scheduleRender();
});

// ---------- stream ----------
function streamHead(metrics, others, syntheses) {
  const head = $("stream-head");
  const scope = state.focus
    ? `for <b>${esc(state.focus.label)}</b> · <button type="button" class="linkish" id="focus-clear">show all in view</button>`
    : "in view";
  head.innerHTML = (state.offline ? `<div class="bad">Server unreachable: the cards below are stale. Restart serve; the view refreshes on the next change.</div>` : "") +
    `${metrics} metric cards · ${others} other cards ${scope}` +
    (state.unplaced ? ` · <button type="button" class="linkish" id="unplaced-toggle">${state.unplaced} without a place</button>` : "");
  const clear = $("focus-clear");
  if (others) {
    head.insertAdjacentHTML("beforeend", `<div class="stream-filters">${[["all", "All"], ["syntheses", `Syntheses (${syntheses})`], ["highlights", `Highlights (${others - syntheses})`]].map(([key, label]) =>
      `<button type="button" aria-pressed="${state.streamFilter === key}" data-filter="${key}">${label}</button>`).join("")}</div>`);
    for (const button of head.querySelectorAll("[data-filter]")) button.onclick = () => {
      state.streamFilter = button.dataset.filter;
      renderStream();
    };
  }
  if (clear) clear.onclick = clearFocus;
  const toggle = $("unplaced-toggle");
  if (toggle) toggle.onclick = async () => {
    state.unplacedOpen = true;
    state.viewsOpen = false;
    state.sessionsOpen = false;
    await loadUnplaced();
    renderStream();
  };
}

function emptyNotice() {
  const w = state.windows[state.layer] || {};
  const label = layerLabel(state.layer);
  const range = w.first ? `${label} data runs from ${w.first} to ${w.last}.` : `No ${label} data is ingested yet.`;
  const offer = w.first && (state.start !== w.start || state.end !== w.end)
    ? ` <button type="button" class="action" id="use-layer-window">Show ${esc(w.start)} – ${esc(w.end)}</button>` : "";
  return `<div class="empty">Nothing on ${esc(label)} ${state.focus ? `for ${esc(state.focus.label)}` : "in view"} between ${esc(state.start)} and ${esc(state.end)}. ${esc(range)}${offer}
    <div class="meta">Click a place or an arc to dig.</div></div>`;
}

// A list view (cards without a place, or sessions) with a debounced text filter.
function listView(head, query, onQuery, cards, onPick) {
  $("stream-head").innerHTML = `<button type="button" class="linkish" id="list-back">← back to cards in view</button> · ${head}`;
  $("list-back").onclick = () => { state.viewsOpen = state.unplacedOpen = state.sessionsOpen = false; renderStream(); };
  $("stream").insertAdjacentHTML("beforeend", `<input type="search" id="list-q" class="search" placeholder="Filter by text" value="${esc(query)}">`);
  let timer;
  $("list-q").oninput = (e) => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      await onQuery(e.target.value);
      const box = $("list-q");
      if (!box) return;
      box.focus();
      box.setSelectionRange(box.value.length, box.value.length);
    }, 250);
  };
  if (!cards.length) $("stream").insertAdjacentHTML("beforeend", `<div class="empty">No card matches.</div>`);
  for (const c of cards) {
    const el = document.createElement("article");
    el.className = "card" + (onPick ? " pick" : "");
    el.innerHTML = onPick ? sessionHtml(c) : cardHtml(c);
    if (onPick) {
      el.tabIndex = 0;
      el.onclick = () => onPick(c);
      el.onkeydown = (e) => { if (e.key === "Enter") onPick(c); };
    }
    $("stream").appendChild(el);
  }
}

function renderUnplaced() {
  listView(`${state.unplacedMatches} of ${state.unplaced} ${esc(layerLabel(state.layer))} cards without a place, ${esc(state.start)} – ${esc(state.end)}`,
    state.unplacedQuery, async (q) => { state.unplacedQuery = q; await loadUnplaced(); renderStream(); }, state.unplacedCards || [], null);
}

function renderSessions() {
  listView(`${state.sessions.length} dig sessions, newest first; pick one to open it on the map`,
    state.sessionsQuery, async (q) => { state.sessionsQuery = q; await loadSessions(); renderStream(); }, state.sessions, selectSession);
}

function sessionHtml(c) {
  if (c.kind === "view") {
    const a = c.attrs;
    const badges = [a.markdown_pointer && "md", a.data_pointer && "json"].filter(Boolean)
      .map((label) => `<span class="badge">${label}</span>`).join(" ");
    return `<div class="kind">${esc(a.slug)} ${c.visibility === "private" ? '<span class="badge private">private</span>' : ""} ${badges}</div>
      <h3>${esc(c.title)}</h3><div class="meta">${esc(c.places.map((p) => p.name).join(" · "))}</div><p>${esc(a.summary)}</p>`;
  }
  const badges = [
    `<span class="badge">${esc(c.status || "done")}</span>`,
    c.visibility === "private" ? '<span class="badge private">private</span>' : "",
    c.staleness > 0 ? `<span class="badge stale">${c.staleness} new events since</span>` : "",
  ].join("");
  const places = (c.places || []).map((p) => p.name).join(" · ") || "no place";
  return `<div class="kind">${esc(c.layer ? layerLabel(c.layer) : "any layer")} ${badges}</div><h3>${esc(c.question || c.title)}</h3>
    <div class="meta">${esc(places)}${c.window_start ? ` · ${esc(c.window_start)} – ${esc(c.window_end)}` : ""} · as of ${esc(String(c.as_of).slice(0, 16))}</div>`;
}

function renderStream() {
  const stream = $("stream");
  const live = new Map();
  // Disconnecting an iframe (even briefly) destroys its browsing context.
  for (const el of Array.from(stream.children)) {
    const id = el.querySelector("iframe.view-frame")?.dataset.cardId;
    if (id && state.previews.has(id)) {
      live.set(id, el);
      el.hidden = state.viewsOpen || state.sessionsOpen || state.unplacedOpen;
    } else el.remove();
  }
  if (state.viewsOpen) return listView(`${state.views.length} views`, state.viewsQuery,
    async (q) => { state.viewsQuery = q; await loadViews(); renderStream(); }, state.views, selectSession);
  if (state.sessionsOpen) return renderSessions();
  if (state.unplacedOpen) return renderUnplaced();
  const selected = state.pinnedView && state.pinnedView.card_id === state.pinned ? [state.pinnedView, ...state.digs] : state.digs;
  const all = [...selected, ...state.cards.filter((c) => !selected.some((d) => d.card_id === c.card_id))]
    .filter((c) => c.card_id === state.pinned || inFocus(c));
  const metrics = all.filter((c) => c.kind === "metric").length;
  const synthesis = (c) => ["view", "dig", "note"].includes(c.kind);
  streamHead(metrics, all.length - metrics, all.filter(synthesis).length);
  const rank = (c) => c.card_id === state.pinned ? -1 : c.kind === "metric" ? 0 : synthesis(c) ? 1 : ["instrument", "market"].includes(c.kind) ? 2 : 3;
  all.sort((a, b) => rank(a) - rank(b));
  if (state.profile && state.focus) all.splice(all[0]?.card_id === state.pinned ? 1 : 0, 0, { card_id: "profile", kind: "profile", data: state.profile.data });
  if (!all.length) {
    for (const el of live.values()) el.hidden = true;
    stream.insertAdjacentHTML("beforeend", emptyNotice());
    const use = $("use-layer-window");
    if (use) use.onclick = () => { setWindow(state.windows[state.layer]); state.touched = false; refresh(); };
    return;
  }
  let order = 0;
  for (const c of all) {
    if (!["profile", "metric"].includes(c.kind) && state.streamFilter !== "all" &&
        synthesis(c) !== (state.streamFilter === "syntheses")) continue;
    const existing = live.get(c.card_id);
    const el = existing || document.createElement("article");
    el.hidden = false;
    if (!stream.moveBefore) el.style.order = order++;
    el.className = "card" + (c.status === "streaming" ? " streaming" : "") + (c.kind === "profile" ? " profile" : "");
    if (!existing) el.innerHTML = c.kind === "profile" ? profileHtml(c.data) : cardHtml(c);
    if (c.kind !== "profile") {
      el.onmouseenter = () => highlight(c);
      el.onmouseleave = () => highlight(null);
    }
    el.onclick = (e) => {
      const act = e.target.dataset?.act;
      const picked = el.querySelector(".agent-pick")?.value || state.agent;
      if (act === "refresh") dig(c.trigger || triggerFromCard(c), { refresh: c.card_id, agent: picked });
      else if (act === "resume") dig(c.trigger || triggerFromCard(c), { resume: c.card_id, agent: picked });
      else if (act === "export") exportCard(c);
      else if (act === "preview-view") {
        if (!state.previews.delete(c.card_id)) state.previews.add(c.card_id);
        el.innerHTML = cardHtml(c);
      }
    };
    if (existing) {
      live.delete(c.card_id);
      if (stream.moveBefore && el !== stream.lastElementChild) stream.moveBefore(el, null);
    } else stream.appendChild(el);
  }
  for (const el of live.values()) el.hidden = true;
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
  const novault = state.vault ? "" : `<div class="meta warn">No notes vault attached: answers use the store and public sources only.</div>`;
  const html = `<div class="popup"><h4>${esc(title)}</h4><div class="meta">${esc(meta)}</div>${novault}
    <textarea id="${id}" rows="3" placeholder="Question (optional): what is happening here on the ${esc(layerLabel(state.layer))} layer?"></textarea>
    <label class="field">Model <select id="${id}-agent">${agentOptionsHtml(state.agent, true)}</select></label>
    <div class="actions"><button class="action" id="${id}-go">Dig</button></div></div>`;
  return { html, bind: (popup) => {
    document.getElementById(`${id}-go`).onclick = () => {
      trigger.question = document.getElementById(id).value.trim();
      const agent = document.getElementById(`${id}-agent`)?.value || state.agent;
      popup.remove();
      dig(trigger, { agent });
    };
  } };
}

function baseTrigger(extra) {
  return { layer: state.layer, topic: state.topic, start: state.start, end: state.end, question: "", ...extra };
}

function placePopup(p, lngLat) {
  const f = digForm(p.name, `${p.level} · ${layerLabel(state.layer)}: ${fmt(Number(p.value))} in window`, baseTrigger({ places: [p.place_id] }));
  const popup = new maplibregl.Popup({ maxWidth: "280px" }).setLngLat(lngLat).setHTML(f.html).addTo(map);
  f.bind(popup);
  setFocus([p.place_id], p.name);
}

function corridorPopup(c, lngLat) {
  const dirs = Object.entries(JSON.parse(c.directions || "{}")).map(([k, v]) => `${k.split(">").map((id) => state.places.find((p) => p.place_id === id)?.name || id).join(" → ")}: ${fmt(v)}`).join("; ");
  const f = digForm(`${c.a} ↔ ${c.b}`, dirs, baseTrigger({ places: [c.a_id, c.b_id], corridor: c.corridor_id }));
  const popup = new maplibregl.Popup({ maxWidth: "300px" }).setLngLat(lngLat).setHTML(f.html).addTo(map);
  f.bind(popup);
  setFocus([c.a_id, c.b_id], `${c.a} ↔ ${c.b}`, c.corridor_id);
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
  const pending = { card_id: "pending-" + Date.now(), kind: "dig", status: "streaming", producer: "dig", question: trigger.question || "Dig", body: "", places: (trigger.places || []).map((id) => ({ ...state.places.find((p) => p.place_id === id), role: "subject" })), bbox: trigger.bbox, trigger, timeline: { steps: [], summary: null } };
  const upsert = (step) => {
    const steps = pending.timeline.steps;
    const i = steps.findIndex((s) => s.id === step.id);
    if (i >= 0) steps[i] = step; else steps.push(step);
  };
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
      if (ev === "step") upsert(data);
      else if (ev === "text") {
        const step = pending.timeline.steps.find((s) => s.id === data.id);
        if (step) step.text += data.delta;
        else upsert({ id: data.id, kind: "text", status: "running", text: data.delta, detail: {} });
      }
      else if (ev === "summary") pending.timeline.summary = data;
      else if (ev === "card") { const timeline = pending.timeline; Object.assign(pending, data, { trigger, timeline }); pending.card_id = data.card_id; }
      else if (ev === "error") { pending.status = "failed"; pending.error = data.message; }
      scheduleRender();
    }
  }
  if (pending.status === "streaming") pending.status = "done";
  renderStream();
}

async function exportCard(c) {
  if (!confirm("Write this card as a draft into the configured export directory?")) return;
  const r = await fetch("/api/export", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ card_id: c.card_id }) }).then((r) => r.json());
  alert(r.path ? `Draft written: ${r.path}` : `Export failed: ${r.error}`);
}
